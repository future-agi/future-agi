"""A saved provider key the provider rejects: recorded on the key entry,
admins told once a day, further rows failing fast with one clear message."""

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import litellm
import openai
import pytest
from asgiref.sync import async_to_sync
from django.core import mail
from django.db import transaction
from django.utils import timezone

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from agentic_eval.core_evals.run_prompt.error_handler import (
    ACCESS_DENIED_USER_MESSAGE,
    find_provider_auth_error,
    litellm_try_except,
)
from agentic_eval.core_evals.run_prompt.litellm_models import MissingProviderKeyError
from agentic_eval.core_evals.run_prompt.litellm_response import RunPrompt
from agentic_eval.core_evals.run_prompt.runprompt_handlers import ModelHandlerContext
from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers import LLMHandler
from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.stt_handler import (
    StandardSTTHandler,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.tts import (
    SpeechAPIHandler,
)
from model_hub.models.api_key import ApiKey, ProviderKeyAuthEmailClaim
from model_hub.services.provider_key_auth import (
    SHORT_CIRCUIT_THRESHOLD,
    SHORT_CIRCUIT_WINDOW,
    ProviderKeyRejectedError,
    provider_key_rejected_message,
    record_auth_failure,
    record_auth_success,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

RAW_KEY = "sk-provider-key-auth-test-0123456789abcdef"
STATE_FIELDS = (
    "auth_failed_at",
    "auth_error_class",
    "auth_failure_count",
    "auth_failure_notified_at",
)
RESPONSE_MODULE = "agentic_eval.core_evals.run_prompt.litellm_response"


@pytest.fixture
def organization(db):
    return Organization.objects.create(name="Provider Key Auth Org")


def _org_user(email, organization, role, membership_org=None, active=True):
    """A user whose legacy fields name ``organization`` with ``role``, and
    whose membership (in ``membership_org``, default the same) has the
    matching level and is active or removed."""
    user = User.objects.create_user(
        email=email,
        password="testpassword123",
        name=email.split("@")[0],
        organization=organization,
        organization_role=role,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=membership_org or organization,
        role=role,
        level=Level.STRING_TO_LEVEL[role],
        is_active=active,
    )
    return user


@pytest.fixture
def owner(db, organization):
    return _org_user("key-owner@example.com", organization, OrganizationRoles.OWNER)


@pytest.fixture
def capture_email(settings, django_capture_on_commit_callbacks):
    settings.PROVIDER_KEY_AUTH_EMAIL_ENABLED = True
    return django_capture_on_commit_callbacks


@pytest.fixture
def saved_key(db, organization, owner):
    return ApiKey.no_workspace_objects.create(
        provider="openai",
        organization=organization,
        key=RAW_KEY,
        user=owner,
    )


@pytest.fixture
def second_key(organization, owner):
    return ApiKey.no_workspace_objects.create(
        provider="anthropic", organization=organization, user=owner, key=RAW_KEY
    )


class RejectingHandler:
    """The provider answers 401, raised the way the LLM handler raises it."""

    def execute_sync(self, streaming=False):
        with litellm_try_except():
            raise litellm.AuthenticationError(
                message=f"Incorrect API key provided: {RAW_KEY}",
                model="gpt-4o",
                llm_provider="openai",
            )


class AcceptingHandler:
    def execute_sync(self, streaming=False):
        response = MagicMock(failure=None)
        response.to_value_info.return_value = ("ok", {"data": {"response": "ok"}})
        return response


class AsyncRejectingHandler:
    async def execute_async(self, streaming=False):
        return RejectingHandler().execute_sync(streaming=streaming)


class AsyncAcceptingHandler:
    async def execute_async(self, streaming=False):
        return AcceptingHandler().execute_sync(streaming=streaming)


def _run_prompt(organization_id):
    return RunPrompt(
        model="gpt-4o",
        messages=[{"role": "user", "content": "Hello"}],
        organization_id=str(organization_id),
        output_format="text",
        temperature=0.7,
        frequency_penalty=0.0,
        presence_penalty=0.0,
        max_tokens=100,
        top_p=1.0,
        response_format=None,
        tool_choice=None,
        tools=None,
    )


def _run_row_with_key_lookup(organization_id, handler, run_async=False):
    """One row through the run-prompt path with the real model manager, so
    the saved key is looked up as it is in production; only the handler that
    calls the provider is replaced."""
    run_prompt = _run_prompt(organization_id)
    with patch(
        f"{RESPONSE_MODULE}.ModelHandlerFactory.create_handler",
        return_value=handler,
    ) as create_handler:
        try:
            if run_async:
                result = async_to_sync(run_prompt._litellm_response_async_new)()
            else:
                result = run_prompt._litellm_response_new()
            return result, create_handler
        except Exception as exc:
            return exc, create_handler


def _audio_context():
    return ModelHandlerContext(
        model="gpt-4o",
        messages=[{"role": "user", "content": "Hello"}],
        organization_id="org-id",
        output_format="audio",
        api_key=RAW_KEY,
        provider="openai",
    )


def _provider_rejection():
    return litellm.AuthenticationError(
        message=f"Incorrect API key provided: {RAW_KEY}",
        model="gpt-4o",
        llm_provider="openai",
    )


def _run_row(saved_key, handler, run_async=False, run_type=None):
    """One row through the run-prompt path, with the key entry loaded fresh as
    the model manager loads it for every row."""
    run_prompt = _run_prompt(saved_key.organization_id)
    with (
        patch(f"{RESPONSE_MODULE}.LiteLLMModelManager") as model_manager,
        patch(
            f"{RESPONSE_MODULE}.ModelHandlerFactory.create_handler",
            return_value=handler,
        ) as create_handler,
    ):
        manager = model_manager.return_value
        manager.get_provider.return_value = "openai"
        manager.get_api_key.return_value = RAW_KEY
        manager.api_key_entry = ApiKey.no_workspace_objects.get(id=saved_key.id)
        try:
            if run_async:
                # async_to_sync keeps the database work on this thread, where
                # the test's transaction can see the saved key.
                result = async_to_sync(run_prompt._litellm_response_async_new)(
                    type=run_type
                )
            else:
                result = run_prompt._litellm_response_new()
            return result, create_handler
        except Exception as exc:
            return exc, create_handler


def _sent_text(message):
    parts = [message.subject, message.body]
    parts.extend(content for content, _ in message.alternatives)
    return "\n".join(parts)


@pytest.mark.django_db
class TestProviderKeyRejection:
    def test_provider_401_records_state_and_notifies_once(
        self, saved_key, owner, capture_email
    ):
        mail.outbox = []

        with capture_email(execute=True):
            first, _ = _run_row(saved_key, RejectingHandler())
            second, _ = _run_row(saved_key, RejectingHandler())

        for error in (first, second):
            assert isinstance(error, ProviderKeyRejectedError)
            assert "openai" in str(error)
            assert "Settings > AI Providers" in str(error)
            assert RAW_KEY not in str(error)

        saved_key.refresh_from_db()
        assert saved_key.auth_failed_at is not None
        assert saved_key.auth_error_class == "AuthenticationError"
        assert saved_key.auth_failure_count == 2
        assert saved_key.auth_failure_notified_at is not None
        for field in STATE_FIELDS:
            assert RAW_KEY not in str(getattr(saved_key, field))
        # The key itself is untouched.
        assert saved_key.actual_key == RAW_KEY

        assert len(mail.outbox) == 1
        (message,) = mail.outbox
        assert message.to == [owner.email]
        assert "openai" in message.subject
        sent = _sent_text(message)
        assert RAW_KEY not in sent
        # No part of the key and none of the provider's message (which echoes it).
        assert RAW_KEY[:12] not in sent
        assert RAW_KEY[-8:] not in sent
        assert "Incorrect API key provided" not in sent

    def test_success_clears_state_but_keeps_notification_stamp(self, saved_key):
        notified_at = timezone.now() - timedelta(hours=1)
        ApiKey.no_workspace_objects.filter(id=saved_key.id).update(
            auth_failed_at=timezone.now(),
            auth_error_class="AuthenticationError",
            auth_failure_count=1,
            auth_failure_notified_at=notified_at,
        )

        result, _ = _run_row(saved_key, AcceptingHandler())

        assert result[0] == "ok"
        saved_key.refresh_from_db()
        assert saved_key.auth_failed_at is None
        assert saved_key.auth_error_class is None
        assert saved_key.auth_failure_count is None
        assert saved_key.auth_failure_notified_at == notified_at

    def test_non_auth_failure_leaves_state_alone(self, saved_key):
        class RateLimitedHandler:
            def execute_sync(self, streaming=False):
                with litellm_try_except():
                    raise litellm.RateLimitError(
                        message="Rate limit reached",
                        model="gpt-4o",
                        llm_provider="openai",
                    )

        error, _ = _run_row(saved_key, RateLimitedHandler())

        assert not isinstance(error, ProviderKeyRejectedError)
        saved_key.refresh_from_db()
        for field in STATE_FIELDS:
            assert getattr(saved_key, field) is None

    @pytest.mark.parametrize("run_async", [False, True])
    def test_an_org_rule_refusal_leaves_the_key_alone(self, saved_key, run_async):
        rule = "your organization's provider lock does not allow provider openai"
        refused = openai.PermissionDeniedError(
            "Error code: 403",
            response=httpx.Response(
                403, request=httpx.Request("POST", "http://gateway.test/v1")
            ),
            body={
                "message": rule,
                "type": "permission_error",
                "code": "model_not_permitted",
                "metadata": {"reason": "org_provider_denied"},
            },
        )
        handler = MagicMock()
        handler.execute_sync.side_effect = refused
        handler.execute_async = AsyncMock(side_effect=refused)

        error, _ = _run_row(saved_key, handler, run_async=run_async)

        assert not isinstance(error, ProviderKeyRejectedError)
        assert str(error) == rule
        saved_key.refresh_from_db()
        for field in STATE_FIELDS:
            assert getattr(saved_key, field) is None

    @pytest.mark.parametrize("run_async", [False, True])
    @pytest.mark.parametrize("denied", [True, False])
    def test_refusals_that_do_not_reject_the_key_never_stop_it(
        self, saved_key, denied, run_async
    ):
        """A 403 for one model, and a 400 that names a tool of the customer."""

        class RefusingHandler:
            def execute_sync(self, streaming=False):
                with litellm_try_except():
                    if denied:
                        raise litellm.PermissionDeniedError(
                            message=f"Project may not use gpt-4o, key {RAW_KEY}",
                            model="gpt-4o",
                            llm_provider="openai",
                            response=httpx.Response(
                                403, request=httpx.Request("POST", "https://x.test")
                            ),
                        )
                    raise litellm.BadRequestError(
                        message="Invalid schema for function 'authenticate_user'",
                        model="gpt-4o",
                        llm_provider="openai",
                    )

            async def execute_async(self, streaming=False):
                return self.execute_sync()

        for _ in range(SHORT_CIRCUIT_THRESHOLD):
            error, _ = _run_row(saved_key, RefusingHandler(), run_async=run_async)
            assert not isinstance(error, ProviderKeyRejectedError)
            assert (str(error) == ACCESS_DENIED_USER_MESSAGE) is denied
            assert RAW_KEY not in str(error)

        saved_key.refresh_from_db()
        for field in STATE_FIELDS:
            assert getattr(saved_key, field) is None
        # Other models on the same key keep running.
        result, create_handler = _run_row(saved_key, AcceptingHandler())
        create_handler.assert_called_once()
        assert result[0] == "ok"

    def test_repeated_rejections_fail_fast_then_probe_after_window(self, saved_key):
        ApiKey.no_workspace_objects.filter(id=saved_key.id).update(
            auth_failed_at=timezone.now(),
            auth_error_class="AuthenticationError",
            auth_failure_count=SHORT_CIRCUIT_THRESHOLD,
            auth_failure_notified_at=timezone.now(),
        )

        error, create_handler = _run_row(saved_key, RejectingHandler())

        assert isinstance(error, ProviderKeyRejectedError)
        create_handler.assert_not_called()
        saved_key.refresh_from_db()
        # A skipped row is not a new rejection.
        assert saved_key.auth_failure_count == SHORT_CIRCUIT_THRESHOLD

        ApiKey.no_workspace_objects.filter(id=saved_key.id).update(
            auth_failed_at=timezone.now() - SHORT_CIRCUIT_WINDOW - timedelta(seconds=1)
        )

        result, create_handler = _run_row(saved_key, AcceptingHandler())

        create_handler.assert_called_once()
        assert result[0] == "ok"
        saved_key.refresh_from_db()
        assert saved_key.auth_failed_at is None

    def test_rejection_of_a_replaced_key_does_not_mark_the_new_one(self, saved_key):
        used = ApiKey.no_workspace_objects.get(id=saved_key.id)
        saved_key.key = "sk-replacement-key-value-0123456789"
        saved_key.save()

        record_auth_failure(used, "AuthenticationError")

        saved_key.refresh_from_db()
        for field in STATE_FIELDS:
            assert getattr(saved_key, field) is None

    def test_success_of_a_replaced_key_keeps_the_new_keys_rejection(self, saved_key):
        ApiKey.no_workspace_objects.filter(id=saved_key.id).update(
            auth_failed_at=timezone.now(),
            auth_error_class="AuthenticationError",
            auth_failure_count=1,
        )
        used = ApiKey.no_workspace_objects.get(id=saved_key.id)
        replacement = ApiKey.no_workspace_objects.get(id=saved_key.id)
        replacement.key = "sk-replacement-key-value-0123456789"
        replacement.save()
        rejected_at = timezone.now()
        ApiKey.no_workspace_objects.filter(id=saved_key.id).update(
            auth_failed_at=rejected_at,
            auth_error_class="AuthenticationError",
            auth_failure_count=2,
        )

        record_auth_success(used)

        saved_key.refresh_from_db()
        assert saved_key.auth_failed_at == rejected_at
        assert saved_key.auth_error_class == "AuthenticationError"
        assert saved_key.auth_failure_count == 2

    def test_success_is_not_recorded_for_a_different_stored_key(self, saved_key):
        ApiKey.no_workspace_objects.filter(id=saved_key.id).update(
            auth_failed_at=timezone.now(),
            auth_error_class="AuthenticationError",
            auth_failure_count=1,
        )
        used = ApiKey.no_workspace_objects.get(id=saved_key.id)
        # The stored key changes without save(), so updated_at stays the same.
        ApiKey.no_workspace_objects.filter(id=saved_key.id).update(
            key=used.encrypt_key("sk-other-key-value-0123456789abcdef")
        )

        record_auth_success(used)

        saved_key.refresh_from_db()
        assert saved_key.updated_at == used.updated_at
        assert saved_key.auth_failed_at is not None
        assert saved_key.auth_failure_count == 1

    def test_email_off_preserves_banner_state_and_fail_fast(
        self, saved_key, settings, django_capture_on_commit_callbacks
    ):
        settings.PROVIDER_KEY_AUTH_EMAIL_ENABLED = False
        mail.outbox = []
        with (
            patch("tfc.utils.email.email_helper") as send,
            django_capture_on_commit_callbacks(execute=True),
        ):
            for _ in range(SHORT_CIRCUIT_THRESHOLD):
                error, handler = _run_row(saved_key, RejectingHandler())
                assert isinstance(error, ProviderKeyRejectedError)
                handler.assert_called_once()
            error, handler = _run_row(saved_key, RejectingHandler())

        assert isinstance(error, ProviderKeyRejectedError)
        handler.assert_not_called()
        saved_key.refresh_from_db()
        assert saved_key.auth_failed_at is not None
        assert saved_key.auth_error_class == "AuthenticationError"
        assert saved_key.auth_failure_count == SHORT_CIRCUIT_THRESHOLD
        send.assert_not_called()
        assert saved_key.auth_failure_notified_at is None
        assert not ProviderKeyAuthEmailClaim.objects.exists()
        assert not mail.outbox

    def test_enabling_mail_does_not_alert_for_existing_rejection(
        self, saved_key, settings, django_capture_on_commit_callbacks
    ):
        mail.outbox = []
        # Both workers loaded the key while it was healthy.
        stale = ApiKey.no_workspace_objects.get(pk=saved_key.pk)
        with django_capture_on_commit_callbacks(execute=True):
            settings.PROVIDER_KEY_AUTH_EMAIL_ENABLED = False
            record_auth_failure(saved_key, "AuthenticationError")
            settings.PROVIDER_KEY_AUTH_EMAIL_ENABLED = True
            record_auth_failure(stale, "AuthenticationError")

        saved_key.refresh_from_db()
        assert saved_key.auth_failure_count == 2
        assert not ProviderKeyAuthEmailClaim.objects.exists()
        assert not mail.outbox

    def test_workers_and_keys_share_one_organization_claim(
        self, saved_key, owner, capture_email
    ):
        mail.outbox = []
        keys = ApiKey.no_workspace_objects
        retry = keys.get(pk=saved_key.pk)
        second_key = keys.create(
            organization_id=saved_key.organization_id,
            user=owner,
            provider="anthropic",
            key=RAW_KEY,
        )
        with capture_email(execute=True):
            record_auth_failure(saved_key, "AuthenticationError")
            record_auth_failure(retry, "AuthenticationError")
            saved_key.refresh_from_db()
            assert saved_key.auth_failure_count == 2
            saved_key.delete()
            record_auth_failure(second_key, "AuthenticationError")

        second_key.refresh_from_db()
        assert second_key.auth_failure_count == 1
        assert second_key.auth_failure_notified_at is None
        assert len(mail.outbox) == 1
        assert "openai" in mail.outbox[0].subject

    def test_first_claim_honors_an_existing_key_notification(
        self, saved_key, owner, capture_email
    ):
        notified_at = timezone.now() - timedelta(hours=1)
        keys = ApiKey.no_workspace_objects
        keys.filter(pk=saved_key.pk).update(
            auth_failure_notified_at=notified_at, deleted=True
        )
        new_key = keys.create(
            organization_id=saved_key.organization_id,
            user=owner,
            provider="anthropic",
            key=RAW_KEY,
        )
        mail.outbox = []
        with capture_email(execute=True):
            record_auth_failure(new_key, "AuthenticationError")

        claim = ProviderKeyAuthEmailClaim.objects.get(pk=new_key.organization_id)
        assert claim.claimed_at == notified_at
        assert not mail.outbox

    def test_only_a_new_rejection_notifies_after_a_day(self, saved_key, capture_email):
        mail.outbox = []
        with capture_email(execute=True):
            record_auth_failure(saved_key, "AuthenticationError")
        assert len(mail.outbox) == 1

        tomorrow = timezone.now() + timedelta(hours=25)
        with patch.object(timezone, "now", return_value=tomorrow):
            with capture_email(execute=True):
                record_auth_failure(saved_key, "AuthenticationError")
            assert len(mail.outbox) == 1
            saved_key.refresh_from_db()
            record_auth_success(saved_key)
            with capture_email(execute=True):
                record_auth_failure(saved_key, "AuthenticationError")
        assert len(mail.outbox) == 2

    @pytest.mark.parametrize("with_history", [False, True])
    @pytest.mark.parametrize(
        "send_error", [OSError, None], ids=["failure", "zero-reached"]
    )
    def test_failed_send_restores_claim_and_allows_next_transition(
        self, saved_key, capture_email, with_history, send_error
    ):
        mail.outbox = []
        now = timezone.now()
        claims = ProviderKeyAuthEmailClaim.objects.filter(pk=saved_key.organization_id)
        previous_notified_at = None
        if with_history:
            # Another key's alert was more recent than this key's last alert.
            previous_claimed_at = now - timedelta(days=2)
            previous_notified_at = now - timedelta(days=3)
            ProviderKeyAuthEmailClaim.objects.create(
                pk=saved_key.organization_id, claimed_at=previous_claimed_at
            )
            ApiKey.no_workspace_objects.filter(pk=saved_key.pk).update(
                auth_failure_notified_at=previous_notified_at
            )

        with (
            patch.object(timezone, "now", return_value=now),
            patch(
                "tfc.utils.email.email_helper", return_value=0, side_effect=send_error
            ) as send,
            capture_email(execute=True),
        ):
            record_auth_failure(saved_key, "AuthenticationError")
            assert claims.get().claimed_at == now
        send.assert_called_once()
        saved_key.refresh_from_db()
        assert saved_key.auth_failed_at == now
        assert saved_key.auth_failure_notified_at == previous_notified_at
        if with_history:
            assert claims.get().claimed_at == previous_claimed_at
        else:
            assert not claims.exists()

        record_auth_success(saved_key)
        later = now + timedelta(minutes=1)
        with (
            patch.object(timezone, "now", return_value=later),
            capture_email(execute=True),
        ):
            record_auth_failure(saved_key, "AuthenticationError")
        assert claims.get().claimed_at == later
        assert len(mail.outbox) == 1

    @pytest.mark.parametrize("with_history", [False, True])
    def test_failed_sender_cannot_release_newer_claim(
        self, saved_key, capture_email, with_history
    ):
        now = timezone.now()
        newer = now + timedelta(days=1, minutes=1)
        claims = ProviderKeyAuthEmailClaim.objects.filter(pk=saved_key.organization_id)
        if with_history:
            ProviderKeyAuthEmailClaim.objects.create(
                pk=saved_key.organization_id, claimed_at=now - timedelta(days=2)
            )

        def fail_after_takeover(*args, **kwargs):
            # The transport was already in flight when a newer sender took over.
            claims.update(claimed_at=newer)
            ApiKey.no_workspace_objects.filter(pk=saved_key.pk).update(
                auth_failure_notified_at=newer
            )
            raise OSError

        with (
            patch.object(timezone, "now", return_value=now),
            patch(
                "tfc.utils.email.email_helper", side_effect=fail_after_takeover
            ) as send,
            capture_email(execute=True),
        ):
            record_auth_failure(saved_key, "AuthenticationError")
        send.assert_called_once()
        assert claims.get().claimed_at == newer
        saved_key.refresh_from_db()
        assert saved_key.auth_failure_notified_at == newer

    @pytest.mark.parametrize("outcome", ["failure", "zero-reached", "delivered"])
    def test_transport_takeover_by_another_key_preserves_both_stamps(
        self, saved_key, second_key, capture_email, outcome
    ):
        now = timezone.now()
        newer = now + timedelta(days=1, minutes=1)

        def finish_after_takeover(*args, **kwargs):
            clock.return_value = newer
            record_auth_failure(second_key, "AuthenticationError")
            clock.return_value = newer + timedelta(seconds=1)
            if outcome == "failure":
                raise OSError
            return int(outcome == "delivered")

        with (
            patch.object(timezone, "now", return_value=now) as clock,
            patch("tfc.utils.email.email_helper", side_effect=finish_after_takeover),
        ):
            with capture_email(execute=False) as pending:
                record_auth_failure(saved_key, "AuthenticationError")
            (first_send,) = pending
            first_send()

        claim = ProviderKeyAuthEmailClaim.objects.get(pk=saved_key.organization_id)
        saved_key.refresh_from_db()
        second_key.refresh_from_db()
        assert claim.claimed_at == newer
        assert saved_key.auth_failure_notified_at == now
        assert second_key.auth_failure_notified_at == newer

    @pytest.mark.parametrize("with_history", [False, True])
    def test_delayed_sender_skips_mail_after_newer_claim_delivers(
        self, saved_key, second_key, capture_email, with_history
    ):
        mail.outbox = []
        now = timezone.now()
        if with_history:
            ProviderKeyAuthEmailClaim.objects.create(
                pk=saved_key.organization_id, claimed_at=now - timedelta(days=2)
            )
        with (
            patch.object(timezone, "now", return_value=now),
            capture_email(execute=False) as pending,
        ):
            record_auth_failure(saved_key, "AuthenticationError")
        (delayed_send,) = pending

        # Another key takes the org claim; the first key's own stamp still matches.
        newer = now + timedelta(days=1, minutes=1)
        with patch.object(timezone, "now", return_value=newer):
            with capture_email(execute=True):
                record_auth_failure(second_key, "AuthenticationError")
            assert len(mail.outbox) == 1
            assert "anthropic" in mail.outbox[0].subject
            delayed_send()
        assert len(mail.outbox) == 1
        claim = ProviderKeyAuthEmailClaim.objects.get(pk=saved_key.organization_id)
        assert claim.claimed_at == newer
        second_key.refresh_from_db()
        assert second_key.auth_failure_notified_at == newer
        saved_key.refresh_from_db()
        assert saved_key.auth_failure_notified_at == now

    def test_rejection_email_waits_for_commit(self, saved_key, capture_email):
        mail.outbox = []
        claims = ProviderKeyAuthEmailClaim.objects.filter(pk=saved_key.organization_id)
        with capture_email(execute=True):
            with transaction.atomic():
                record_auth_failure(saved_key, "AuthenticationError")
                assert claims.exists()
                transaction.set_rollback(True)
        assert not claims.exists()
        assert not mail.outbox

        with capture_email(execute=True):
            with transaction.atomic():
                record_auth_failure(saved_key, "AuthenticationError")
                assert not mail.outbox
        assert len(mail.outbox) == 1

    def test_org_email_window_starts_at_delivery(self, saved_key, capture_email):
        mail.outbox = []
        start = timezone.now()
        with (
            patch.object(timezone, "now", return_value=start),
            capture_email(execute=False) as pending,
        ):
            record_auth_failure(saved_key, "AuthenticationError")
        assert not mail.outbox
        (delayed_send,) = pending
        sent_at = start + timedelta(hours=23)
        with patch.object(timezone, "now", return_value=sent_at):
            delayed_send()
        assert len(mail.outbox) == 1
        claim = ProviderKeyAuthEmailClaim.objects.get(pk=saved_key.organization_id)
        assert claim.claimed_at == sent_at

        for elapsed, expected_count in (
            (timedelta(hours=2), 1),
            (timedelta(hours=23, minutes=59), 1),
            (timedelta(hours=24, minutes=1), 2),
        ):
            saved_key.refresh_from_db()
            record_auth_success(saved_key)
            with (
                patch.object(timezone, "now", return_value=sent_at + elapsed),
                capture_email(execute=True),
            ):
                record_auth_failure(saved_key, "AuthenticationError")
            assert len(mail.outbox) == expected_count

    @pytest.mark.parametrize("run_type", [None, "run_prompt"])
    def test_async_path_records_fails_fast_and_clears(self, saved_key, run_type):
        for _ in range(SHORT_CIRCUIT_THRESHOLD):
            error, _ = _run_row(
                saved_key, AsyncRejectingHandler(), run_async=True, run_type=run_type
            )
            assert isinstance(error, ProviderKeyRejectedError)
            assert "Settings > AI Providers" in str(error)
            assert RAW_KEY not in str(error)

        saved_key.refresh_from_db()
        assert saved_key.auth_failed_at is not None
        assert saved_key.auth_error_class == "AuthenticationError"
        assert saved_key.auth_failure_count == SHORT_CIRCUIT_THRESHOLD

        error, create_handler = _run_row(
            saved_key, AsyncRejectingHandler(), run_async=True, run_type=run_type
        )
        assert isinstance(error, ProviderKeyRejectedError)
        create_handler.assert_not_called()

        ApiKey.no_workspace_objects.filter(id=saved_key.id).update(
            auth_failed_at=timezone.now() - SHORT_CIRCUIT_WINDOW - timedelta(seconds=1)
        )
        result, _ = _run_row(
            saved_key, AsyncAcceptingHandler(), run_async=True, run_type=run_type
        )

        assert result[0] == "ok"
        saved_key.refresh_from_db()
        assert saved_key.auth_failed_at is None
        assert saved_key.auth_failure_count is None

    def test_custom_model_credentials_are_not_tracked(self, saved_key):
        run_prompt = RunPrompt(
            model="gpt-4o",
            messages=[{"role": "user", "content": "Hello"}],
            organization_id=str(saved_key.organization_id),
            output_format="text",
            temperature=0.7,
            frequency_penalty=0.0,
            presence_penalty=0.0,
            max_tokens=100,
            top_p=1.0,
            response_format=None,
            tool_choice=None,
            tools=None,
        )
        with (
            patch(f"{RESPONSE_MODULE}.LiteLLMModelManager") as model_manager,
            patch(
                f"{RESPONSE_MODULE}.ModelHandlerFactory.create_handler",
                return_value=RejectingHandler(),
            ),
        ):
            manager = model_manager.return_value
            manager.get_provider.return_value = "openai"
            manager.get_api_key.return_value = {"key": RAW_KEY}
            manager.api_key_entry = None

            with pytest.raises(Exception) as exc_info:
                run_prompt._litellm_response_new()

        assert not isinstance(exc_info.value, ProviderKeyRejectedError)
        saved_key.refresh_from_db()
        assert saved_key.auth_failed_at is None


@pytest.mark.django_db
class TestRejectionRecipients:
    def test_sole_admin_removed_before_dispatch_releases_claim(
        self, saved_key, owner, capture_email
    ):
        claims = ProviderKeyAuthEmailClaim.objects.filter(pk=saved_key.organization_id)
        with capture_email(execute=False) as pending:
            record_auth_failure(saved_key, "AuthenticationError")
        (dispatch,) = pending
        saved_key.refresh_from_db()
        assert saved_key.auth_failure_notified_at == claims.get().claimed_at

        OrganizationMembership.no_workspace_objects.filter(
            organization_id=saved_key.organization_id, user=owner
        ).update(is_active=False)
        with patch("tfc.utils.email.email_helper") as send:
            dispatch()
        send.assert_not_called()
        assert not claims.exists()
        saved_key.refresh_from_db()
        assert saved_key.auth_failure_notified_at is None
        assert saved_key.auth_failed_at is not None

    def test_only_active_admins_of_the_keys_organization_are_emailed(
        self, organization, capture_email
    ):
        other_org = Organization.objects.create(name="Provider Key Auth Other Org")
        active_admin = _org_user(
            "active-admin@example.com", organization, OrganizationRoles.ADMIN
        )
        # Removed from this organization; the legacy fields still name it.
        _org_user(
            "removed-admin@example.com",
            organization,
            OrganizationRoles.ADMIN,
            active=False,
        )
        # An admin only in another organization; the legacy fields name this one.
        _org_user(
            "other-org-admin@example.com",
            organization,
            OrganizationRoles.ADMIN,
            membership_org=other_org,
        )
        _org_user("member@example.com", organization, OrganizationRoles.MEMBER)
        key = ApiKey.no_workspace_objects.create(
            provider="openai",
            organization=organization,
            key=RAW_KEY,
            user=active_admin,
        )
        mail.outbox = []

        with capture_email(execute=True):
            record_auth_failure(
                ApiKey.no_workspace_objects.get(id=key.id), "AuthenticationError"
            )

        assert len(mail.outbox) == 1
        assert mail.outbox[0].to == [active_admin.email]


@pytest.mark.django_db
class TestSavedKeyResolution:
    """The real model manager resolves the organization's saved key; only the
    handler that would call the provider is replaced."""

    def test_rejection_of_the_resolved_key_is_recorded(self, saved_key):
        error, create_handler = _run_row_with_key_lookup(
            saved_key.organization_id, RejectingHandler()
        )

        assert isinstance(error, ProviderKeyRejectedError)
        (context,), _ = create_handler.call_args
        assert context.api_key == RAW_KEY
        assert context.uses_saved_provider_key is True
        saved_key.refresh_from_db()
        assert saved_key.auth_failed_at is not None
        assert saved_key.auth_error_class == "AuthenticationError"
        assert saved_key.auth_failure_count == 1

    def test_resolved_key_fails_fast_after_repeated_rejections(self, saved_key):
        ApiKey.no_workspace_objects.filter(id=saved_key.id).update(
            auth_failed_at=timezone.now(),
            auth_error_class="AuthenticationError",
            auth_failure_count=SHORT_CIRCUIT_THRESHOLD,
            auth_failure_notified_at=timezone.now(),
        )

        error, create_handler = _run_row_with_key_lookup(
            saved_key.organization_id, RejectingHandler()
        )

        assert isinstance(error, ProviderKeyRejectedError)
        create_handler.assert_not_called()

    def test_success_with_the_resolved_key_clears_its_state(self, saved_key):
        ApiKey.no_workspace_objects.filter(id=saved_key.id).update(
            auth_failed_at=timezone.now(),
            auth_error_class="AuthenticationError",
            auth_failure_count=1,
        )

        result, _ = _run_row_with_key_lookup(
            saved_key.organization_id, AsyncAcceptingHandler(), run_async=True
        )

        assert result[0] == "ok"
        saved_key.refresh_from_db()
        assert saved_key.auth_failed_at is None
        assert saved_key.auth_failure_count is None

    def test_another_organizations_key_is_never_resolved(self, saved_key):
        other_org = Organization.objects.create(name="Provider Key Auth No Key Org")

        error, create_handler = _run_row_with_key_lookup(
            other_org.id, RejectingHandler()
        )

        assert isinstance(error, MissingProviderKeyError)
        create_handler.assert_not_called()
        saved_key.refresh_from_db()
        for field in STATE_FIELDS:
            assert getattr(saved_key, field) is None


@pytest.mark.django_db
class TestAudioRejection:
    """STT and TTS handlers return a failed response instead of raising; the
    provider's rejection of the saved key is still recorded."""

    def test_stt_rejection_is_recorded(self, saved_key):
        with patch.object(
            StandardSTTHandler,
            "_execute_transcription",
            side_effect=_provider_rejection(),
        ):
            error, _ = _run_row(saved_key, StandardSTTHandler(_audio_context()))

        assert isinstance(error, ProviderKeyRejectedError)
        assert RAW_KEY not in str(error)
        saved_key.refresh_from_db()
        assert saved_key.auth_error_class == "AuthenticationError"
        assert saved_key.auth_failure_count == 1

    def test_tts_rejection_is_recorded_on_the_async_path(self, saved_key):
        with (
            patch.object(
                SpeechAPIHandler,
                "_extract_input_text",
                return_value="Hello",
            ),
            patch.object(
                SpeechAPIHandler,
                "_build_speech_params",
                return_value={"model": "tts-1", "input": "Hello"},
            ),
            patch(
                "litellm.aspeech",
                new=AsyncMock(side_effect=_provider_rejection()),
            ),
        ):
            error, _ = _run_row(
                saved_key, SpeechAPIHandler(_audio_context()), run_async=True
            )

        assert isinstance(error, ProviderKeyRejectedError)
        saved_key.refresh_from_db()
        assert saved_key.auth_error_class == "AuthenticationError"
        assert saved_key.auth_failure_count == 1

    def test_other_audio_failures_are_not_recorded(self, saved_key):
        with patch.object(
            StandardSTTHandler,
            "_execute_transcription",
            side_effect=RuntimeError("audio could not be decoded"),
        ):
            error, _ = _run_row(saved_key, StandardSTTHandler(_audio_context()))

        assert not isinstance(error, ProviderKeyRejectedError)
        saved_key.refresh_from_db()
        for field in STATE_FIELDS:
            assert getattr(saved_key, field) is None


def _stream_rejected_row(uses_saved_provider_key):
    """A streamed row the provider answers with 401; returns what the
    websocket was sent and what was cached for the row."""
    ws_manager = MagicMock()
    ws_manager.is_streaming_stopped.return_value = False
    handler = LLMHandler(
        ModelHandlerContext(
            model="gpt-4o",
            messages=[{"role": "user", "content": "Hello"}],
            organization_id="org-id",
            api_key=RAW_KEY,
            provider="openai",
            ws_manager=ws_manager,
            template_id="template-id",
            version="v1",
            result_index=0,
            num_results=1,
            uses_saved_provider_key=uses_saved_provider_key,
        )
    )
    rejection = litellm.AuthenticationError(
        message=f"Incorrect API key provided: {RAW_KEY}",
        model="gpt-4o",
        llm_provider="openai",
    )
    with patch("litellm.completion", side_effect=rejection):
        with pytest.raises(Exception) as exc_info:
            handler.execute_sync(streaming=True)

    sent = ws_manager.send_error_message.call_args.kwargs["error"]
    cached = ws_manager.set_cached_response.call_args.kwargs["response_data"]
    return exc_info.value, sent, cached["error"]


@pytest.mark.django_db
class TestStreamedRejection:
    def test_saved_key_rejection_streams_the_clear_message(self):
        error, sent, cached = _stream_rejected_row(uses_saved_provider_key=True)

        expected = provider_key_rejected_message("openai")
        assert sent == expected
        assert cached == expected
        assert RAW_KEY not in sent
        # The provider's error stays in the chain for the run to record.
        assert find_provider_auth_error(error) is not None

    def test_other_credentials_keep_the_provider_message(self):
        _, sent, cached = _stream_rejected_row(uses_saved_provider_key=False)

        assert sent == cached
        assert sent != provider_key_rejected_message("openai")
