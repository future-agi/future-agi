"""AgentDefinition.api_key is stored encrypted (OME-2268 G01).

Every assertion about storage reads the raw column with a cursor: the model
attribute decrypts, so it would pass on plaintext as well.
"""

from io import StringIO
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from rest_framework import status

from simulate.management.commands import encrypt_agent_api_keys as command_module
from simulate.models import AgentDefinition, AgentVersion
from simulate.models.fields import (
    ENCRYPTED_PREFIX,
    decrypt_stored_token,
    encrypt_stored_token,
)
from simulate.serializers.agent_definition import AgentDefinitionSerializer
from simulate.tests.test_provider_sync import GET, VAPI, provider_answer

pytestmark = pytest.mark.django_db

KEY = "sk-at-rest-provider-secret-123456"
OTHER_KEY = "sk-at-rest-rotated-secret-654321"


def _raw(agent_id):
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT api_key FROM simulate_agent_definition WHERE id = %s",
            [agent_id],
        )
        return cursor.fetchone()[0]


def _write_raw(agent_id, value):
    with connection.cursor() as cursor:
        cursor.execute(
            "UPDATE simulate_agent_definition SET api_key = %s WHERE id = %s",
            [value, agent_id],
        )


def _assert_encrypted(agent_id, plaintext):
    raw = _raw(agent_id)
    assert raw.startswith(ENCRYPTED_PREFIX)
    assert plaintext not in raw
    assert decrypt_stored_token(raw) == plaintext


def _agent(organization, workspace, *, name="At Rest Agent", api_key=KEY):
    return AgentDefinition.no_workspace_objects.create(
        agent_name=name,
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        provider="vapi",
        inbound=True,
        languages=["en"],
        description="Agent whose provider key must not be stored in plaintext",
        api_key=api_key,
        organization=organization,
        workspace=workspace,
    )


class TestEveryWriterStoresCiphertext:
    def test_create_stores_ciphertext_and_reads_plaintext(
        self, organization, workspace
    ):
        agent = _agent(organization, workspace)

        _assert_encrypted(agent.id, KEY)
        assert agent.api_key == KEY
        assert AgentDefinition.no_workspace_objects.get(id=agent.id).api_key == KEY
        assert list(
            AgentDefinition.no_workspace_objects.filter(id=agent.id).values_list(
                "api_key", flat=True
            )
        ) == [KEY]

    def test_save_and_update_store_ciphertext(self, organization, workspace):
        agent = _agent(organization, workspace)

        agent.api_key = OTHER_KEY
        agent.save(update_fields=["api_key"])
        _assert_encrypted(agent.id, OTHER_KEY)

        AgentDefinition.no_workspace_objects.filter(id=agent.id).update(api_key=KEY)
        _assert_encrypted(agent.id, KEY)
        agent.refresh_from_db()
        assert agent.api_key == KEY

    def test_bulk_create_and_bulk_update_store_ciphertext(
        self, organization, workspace
    ):
        first, second = AgentDefinition.no_workspace_objects.bulk_create(
            [
                AgentDefinition(
                    agent_name=f"Bulk {n}",
                    agent_type=AgentDefinition.AgentTypeChoices.VOICE,
                    provider="vapi",
                    inbound=True,
                    description="bulk",
                    api_key=f"{KEY}-{n}",
                    organization=organization,
                    workspace=workspace,
                )
                for n in (1, 2)
            ]
        )
        _assert_encrypted(first.id, f"{KEY}-1")
        _assert_encrypted(second.id, f"{KEY}-2")

        first.api_key = OTHER_KEY
        second.api_key = ""
        AgentDefinition.no_workspace_objects.bulk_update([first, second], ["api_key"])
        _assert_encrypted(first.id, OTHER_KEY)
        assert _raw(second.id) == ""

    def test_empty_and_null_are_stored_as_is_and_still_filter(
        self, organization, workspace
    ):
        empty = _agent(organization, workspace, name="Empty", api_key="")
        null = _agent(organization, workspace, name="Null", api_key=None)
        keyed = _agent(organization, workspace, name="Keyed")

        assert _raw(empty.id) == ""
        assert _raw(null.id) is None
        rows = AgentDefinition.no_workspace_objects.filter(
            id__in=[empty.id, null.id, keyed.id]
        )
        assert set(
            rows.exclude(api_key__isnull=True)
            .exclude(api_key="")
            .values_list("id", flat=True)
        ) == {keyed.id}

    def test_version_restore_blanking_write_stays_blank(self, organization, workspace):
        agent = _agent(organization, workspace)
        agent.api_key = ""
        agent.save(update_fields=["api_key"])

        assert _raw(agent.id) == ""
        agent.refresh_from_db()
        assert agent.api_key == ""


class TestReadsAcceptLegacyAndDamagedValues:
    def test_legacy_plaintext_row_still_reads(self, organization, workspace):
        agent = _agent(organization, workspace)
        _write_raw(agent.id, KEY)

        assert AgentDefinition.no_workspace_objects.get(id=agent.id).api_key == KEY

    def test_value_encrypted_under_another_key_reads_back_as_stored(
        self, organization, workspace
    ):
        agent = _agent(organization, workspace)
        foreign = (
            ENCRYPTED_PREFIX
            + Fernet(Fernet.generate_key()).encrypt(b'{"v": "sk-foreign"}').decode()
        )
        _write_raw(agent.id, foreign)

        stored = AgentDefinition.no_workspace_objects.get(id=agent.id)
        assert stored.api_key == foreign
        data = AgentDefinitionSerializer(stored).data
        assert "sk-foreign" not in str(data)
        assert data["api_key"] != foreign

    def test_ciphertext_is_never_encrypted_twice(self):
        once = encrypt_stored_token(KEY)
        assert encrypt_stored_token(once) == once
        assert decrypt_stored_token(once) == KEY

    def test_key_longer_than_varchar_255_ciphertext_fits(self, organization, workspace):
        long_key = "k" * 255
        agent = _agent(organization, workspace, api_key=long_key)

        assert len(_raw(agent.id)) > 255
        _assert_encrypted(agent.id, long_key)


class TestCreateApiStoresCiphertext:
    def test_voice_agent_create_does_not_store_plaintext(self, auth_client):
        payload = {
            "agent_name": "At Rest Voice Bot",
            "agent_type": "voice",
            "provider": "vapi",
            "contact_number": "+12345678901",
            "inbound": True,
            "commit_message": "Initial version",
            "languages": ["en"],
            "description": "A voice bot with provider credentials",
            "api_key": KEY,
            "assistant_id": "asst_at_rest",
            "authentication_method": "api_key",
        }

        with patch(GET, return_value=provider_answer(200, VAPI)):
            response = auth_client.post(
                "/simulate/agent-definitions/create/", payload, format="json"
            )

        assert response.status_code == status.HTTP_201_CREATED
        agent_id = response.json()["agent"]["id"]
        _assert_encrypted(agent_id, KEY)
        assert KEY not in str(response.json())
        agent = AgentDefinition.no_workspace_objects.get(id=agent_id)
        assert agent.api_key == KEY
        version = AgentVersion.objects.filter(agent_definition_id=agent_id).first()
        assert KEY not in str(version.configuration_snapshot)


class TestEncryptAgentApiKeysCommand:
    def _legacy(self, organization, workspace, name, value):
        agent = _agent(organization, workspace, name=name)
        _write_raw(agent.id, value)
        return agent

    def test_empty_table_is_a_no_op(self):
        out = StringIO()
        call_command("encrypt_agent_api_keys", stdout=out)
        assert '"found": 0' in out.getvalue()
        assert '"encrypted": 0' in out.getvalue()

    def test_dry_run_counts_and_writes_nothing(self, organization, workspace):
        agent = self._legacy(organization, workspace, "Legacy", KEY)

        out = StringIO()
        call_command("encrypt_agent_api_keys", "--dry-run", stdout=out)

        assert '"found": 1' in out.getvalue()
        assert '"encrypted": 0' in out.getvalue()
        assert _raw(agent.id) == KEY

    def test_encrypts_legacy_rows_once_and_leaves_the_rest(
        self, organization, workspace
    ):
        legacy = self._legacy(organization, workspace, "Legacy", KEY)
        deleted = self._legacy(organization, workspace, "Deleted", OTHER_KEY)
        AgentDefinition.all_objects.filter(id=deleted.id).update(deleted=True)
        already = _agent(organization, workspace, name="Already")
        already_raw = _raw(already.id)
        empty = _agent(organization, workspace, name="Empty", api_key="")
        null = _agent(organization, workspace, name="Null", api_key=None)

        out = StringIO()
        call_command("encrypt_agent_api_keys", stdout=out)
        assert '"encrypted": 2' in out.getvalue()

        _assert_encrypted(legacy.id, KEY)
        _assert_encrypted(deleted.id, OTHER_KEY)
        assert _raw(already.id) == already_raw
        assert _raw(empty.id) == ""
        assert _raw(null.id) is None

        legacy_raw = _raw(legacy.id)
        again = StringIO()
        call_command("encrypt_agent_api_keys", stdout=again)
        assert '"found": 0' in again.getvalue()
        assert _raw(legacy.id) == legacy_raw

    def test_row_changed_after_read_is_not_overwritten(self, organization, workspace):
        agent = self._legacy(organization, workspace, "Legacy", KEY)
        real_encrypt = command_module.encrypt_stored_token

        def encrypt_after_a_concurrent_edit(value):
            _write_raw(agent.id, OTHER_KEY)
            return real_encrypt(value)

        with patch.object(
            command_module, "encrypt_stored_token", encrypt_after_a_concurrent_edit
        ):
            counts = command_module.encrypt_agent_api_keys()

        assert counts["changed_since_read"] == 1
        assert counts["encrypted"] == 0
        assert _raw(agent.id) == OTHER_KEY

    def test_missing_encryption_key_fails_and_writes_nothing(
        self, organization, workspace, settings
    ):
        agent = self._legacy(organization, workspace, "Legacy", KEY)
        settings.INTEGRATION_ENCRYPTION_KEY = ""

        with pytest.raises(CommandError):
            call_command("encrypt_agent_api_keys", stdout=StringIO())

        assert _raw(agent.id) == KEY

    def test_a_key_made_up_for_the_process_is_refused_and_writes_nothing(
        self, organization, workspace, settings
    ):
        agent = self._legacy(organization, workspace, "Legacy", KEY)
        settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()
        settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = True

        with pytest.raises(CommandError, match="not an ephemeral key"):
            call_command("encrypt_agent_api_keys", stdout=StringIO())
        assert _raw(agent.id) == KEY

        # Counting needs no key.
        out = StringIO()
        call_command("encrypt_agent_api_keys", "--dry-run", stdout=out)
        assert '"found": 1' in out.getvalue()
