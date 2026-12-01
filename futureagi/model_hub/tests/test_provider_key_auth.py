"""A saved provider key the provider rejects: recorded on the key entry,
admins told once a day, further rows failing fast with one clear message."""

from datetime import timedelta
from unittest.mock import MagicMock, patch

import litellm
import pytest
from asgiref.sync import async_to_sync
from django.core import mail
from django.utils import timezone

from accounts.models import Organization, User
from agentic_eval.core_evals.run_prompt.error_handler import (
    find_provider_auth_error,
    litellm_try_except,
)
from agentic_eval.core_evals.run_prompt.litellm_response import RunPrompt
from agentic_eval.core_evals.run_prompt.runprompt_handlers import ModelHandlerContext
from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers import LLMHandler
from model_hub.models.api_key import ApiKey
from model_hub.services import provider_key_auth
from model_hub.services.provider_key_auth import (
    SHORT_CIRCUIT_THRESHOLD,
    SHORT_CIRCUIT_WINDOW,
    ProviderKeyRejectedError,
    provider_key_rejected_message,
    record_auth_failure,
)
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


@pytest.fixture
def owner(db, organization):
    return User.objects.create_user(
        email="key-owner@example.com",
        password="testpassword123",
        name="Key Owner",
        organization=organization,
        organization_role=OrganizationRoles.OWNER,
    )


@pytest.fixture
def saved_key(db, organization, owner):
    return ApiKey.no_workspace_objects.create(
        provider="openai",
        organization=organization,
        key=RAW_KEY,
        user=owner,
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


def _run_row(saved_key, handler, run_async=False):
    """One row through the run-prompt path, with the key entry loaded fresh as
    the model manager loads it for every row."""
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
                result = async_to_sync(run_prompt._litellm_response_async_new)()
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
    def test_provider_401_records_state_and_notifies_once(self, saved_key, owner):
        mail.outbox = []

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
        assert RAW_KEY not in _sent_text(message)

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

    def test_notification_again_after_a_day(self, saved_key):
        mail.outbox = []
        ApiKey.no_workspace_objects.filter(id=saved_key.id).update(
            auth_failure_notified_at=timezone.now() - timedelta(hours=25)
        )

        error, _ = _run_row(saved_key, RejectingHandler())

        assert isinstance(error, ProviderKeyRejectedError)
        assert len(mail.outbox) == 1

    def test_failed_send_releases_the_stamp_for_a_later_retry(self, saved_key):
        with patch.object(
            provider_key_auth,
            "_send_notification",
            side_effect=RuntimeError("nobody reached"),
        ):
            error, _ = _run_row(saved_key, RejectingHandler())

        assert isinstance(error, ProviderKeyRejectedError)
        saved_key.refresh_from_db()
        assert saved_key.auth_failed_at is not None
        assert saved_key.auth_failure_notified_at is None

    def test_async_path_records_fails_fast_and_clears(self, saved_key):
        for _ in range(SHORT_CIRCUIT_THRESHOLD):
            error, _ = _run_row(saved_key, AsyncRejectingHandler(), run_async=True)
            assert isinstance(error, ProviderKeyRejectedError)
            assert "Settings > AI Providers" in str(error)
            assert RAW_KEY not in str(error)

        saved_key.refresh_from_db()
        assert saved_key.auth_failed_at is not None
        assert saved_key.auth_error_class == "AuthenticationError"
        assert saved_key.auth_failure_count == SHORT_CIRCUIT_THRESHOLD

        error, create_handler = _run_row(
            saved_key, AsyncRejectingHandler(), run_async=True
        )
        assert isinstance(error, ProviderKeyRejectedError)
        create_handler.assert_not_called()

        ApiKey.no_workspace_objects.filter(id=saved_key.id).update(
            auth_failed_at=timezone.now() - SHORT_CIRCUIT_WINDOW - timedelta(seconds=1)
        )
        result, _ = _run_row(saved_key, AsyncAcceptingHandler(), run_async=True)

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
