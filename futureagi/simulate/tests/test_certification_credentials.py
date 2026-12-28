"""Named certification credential sets: storage, resolution and isolation."""

from __future__ import annotations

import json

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from accounts.models import Organization
from simulate.models import HostedHarnessSecret
from simulate.services.certification_credentials import (
    GOOGLE_ADC_ALIAS,
    credential_set_secret_refs,
    store_credential_set,
)
from simulate.services.harness_agent_versions import submitted_credentials
from simulate.services.harness_credentials import HOSTED_FILE_KEY_PREFIX
from simulate.services.hosted_harness import HostedHarnessError

ADC_DOC = {
    "type": "service_account",
    "project_id": "cert-test",
    "client_email": "cert@test.iam",
    "private_key": "test-not-a-key",
}
ADC = json.dumps(ADC_DOC, separators=(",", ":"))
VALUES = {
    GOOGLE_ADC_ALIAS: ADC,
    "GOOGLE_CLOUD_PROJECT": "cert-test",
    "LIVEKIT_API_KEY": "lk-key-value",
}

pytestmark = pytest.mark.django_db


def test_resolved_set_delivers_each_value_under_its_runtime_alias(organization):
    store_credential_set(organization, "ride-booking-test", VALUES)

    refs = credential_set_secret_refs(organization, "ride-booking-test")

    assert sorted(refs) == sorted(VALUES)
    for alias, ref in refs.items():
        assert ref["manager"] == "platform-vault"
        assert ref["purpose"] == "target_provider"
        assert ref["key"] != alias
        assert VALUES[alias] not in json.dumps(ref)
    assert refs[GOOGLE_ADC_ALIAS]["key"].startswith(HOSTED_FILE_KEY_PREFIX)

    # The same resolver an environment creation uses reads the values back.
    submitted = submitted_credentials(organization, refs, {})
    assert submitted.secret_set.files[GOOGLE_ADC_ALIAS].content == ADC.encode()
    assert submitted.secret_set.env["GOOGLE_CLOUD_PROJECT"] == "cert-test"
    assert submitted.provider_secrets["LIVEKIT_API_KEY"] == "lk-key-value"


def test_values_are_stored_encrypted(organization):
    credential_set = store_credential_set(organization, "ride-booking-test", VALUES)

    for key in credential_set.refs.values():
        stored = HostedHarnessSecret.objects.get(organization=organization, name=key)
        assert stored.encrypted_value not in VALUES.values()


def test_a_set_is_invisible_to_other_organizations(organization):
    store_credential_set(organization, "ride-booking-test", VALUES)
    other = Organization.objects.create(name="Other org")

    with pytest.raises(HostedHarnessError) as exc:
        credential_set_secret_refs(other, "ride-booking-test")
    assert exc.value.code == "credential_set_missing"


def test_unknown_set_and_missing_value_are_refused(organization):
    with pytest.raises(HostedHarnessError) as exc:
        credential_set_secret_refs(organization, "no-such-set")
    assert exc.value.code == "credential_set_missing"

    credential_set = store_credential_set(organization, "ride-booking-test", VALUES)
    HostedHarnessSecret.objects.filter(
        name=credential_set.refs["LIVEKIT_API_KEY"]
    ).update(deleted=True)
    with pytest.raises(HostedHarnessError) as exc:
        credential_set_secret_refs(organization, "ride-booking-test")
    assert exc.value.code == "credential_value_missing"
    assert exc.value.details == {"name": "LIVEKIT_API_KEY"}


def test_storing_again_replaces_the_set(organization):
    first = store_credential_set(organization, "ride-booking-test", VALUES)
    second = store_credential_set(
        organization, "ride-booking-test", {"GOOGLE_CLOUD_PROJECT": "rotated"}
    )

    assert second.id == first.id
    refs = credential_set_secret_refs(organization, "ride-booking-test")
    assert list(refs) == ["GOOGLE_CLOUD_PROJECT"]
    resolved = submitted_credentials(organization, refs, {}).secret_set
    assert resolved.env["GOOGLE_CLOUD_PROJECT"] == "rotated"


def test_two_sets_with_the_same_alias_use_distinct_vault_keys(organization):
    first = store_credential_set(
        organization,
        "set-one",
        {
            GOOGLE_ADC_ALIAS: ADC,
            "GOOGLE_CLOUD_PROJECT": "project-one",
        },
    )
    second_adc = json.dumps(
        {**ADC_DOC, "project_id": "project-two"}, separators=(",", ":")
    )
    second = store_credential_set(
        organization,
        "set-two",
        {
            GOOGLE_ADC_ALIAS: second_adc,
            "GOOGLE_CLOUD_PROJECT": "project-two",
        },
    )
    assert first.id != second.id

    refs_one = credential_set_secret_refs(organization, "set-one")
    refs_two = credential_set_secret_refs(organization, "set-two")
    for alias in (GOOGLE_ADC_ALIAS, "GOOGLE_CLOUD_PROJECT"):
        assert refs_one[alias]["key"] != refs_two[alias]["key"]
        assert refs_one[alias]["key"] != alias
        assert refs_two[alias]["key"] != alias

    resolved_one = submitted_credentials(organization, refs_one, {}).secret_set
    resolved_two = submitted_credentials(organization, refs_two, {}).secret_set
    assert resolved_one.files[GOOGLE_ADC_ALIAS].content == ADC.encode()
    assert resolved_two.files[GOOGLE_ADC_ALIAS].content == second_adc.encode()
    assert resolved_one.env["GOOGLE_CLOUD_PROJECT"] == "project-one"
    assert resolved_two.env["GOOGLE_CLOUD_PROJECT"] == "project-two"


@pytest.mark.parametrize(
    "values",
    [
        {},
        {"lowercase_alias": "x"},
        {"EMPTY": ""},
        {"SIMULATOR_X": "reserved"},
        {"PLAIN": "enc::v1:already-encrypted"},
        {GOOGLE_ADC_ALIAS: "not json"},
        {GOOGLE_ADC_ALIAS: "[1, 2]"},
        {GOOGLE_ADC_ALIAS: json.dumps({"type": "authorized_user", "project_id": "x"})},
        {GOOGLE_ADC_ALIAS: "enc::v1:already-encrypted"},
    ],
)
def test_invalid_values_are_refused(organization, values):
    with pytest.raises(ValueError):
        store_credential_set(organization, "ride-booking-test", values)


def test_command_reads_files_and_environment_and_never_prints_values(
    organization, tmp_path, monkeypatch, capsys
):
    adc_file = tmp_path / "vertex.json"
    adc_file.write_text(ADC)
    monkeypatch.setenv("LIVEKIT_API_KEY", "lk-key-value")

    call_command(
        "certification_credential_set",
        "--organization",
        str(organization.id),
        "--name",
        "ride-booking-test",
        "--file",
        f"{GOOGLE_ADC_ALIAS}={adc_file}",
        "--env",
        "LIVEKIT_API_KEY",
    )

    output = capsys.readouterr().out
    assert "ride-booking-test" in output
    assert "lk-key-value" not in output and "service_account" not in output
    refs = credential_set_secret_refs(organization, "ride-booking-test")
    assert sorted(refs) == [GOOGLE_ADC_ALIAS, "LIVEKIT_API_KEY"]

    monkeypatch.delenv("LIVEKIT_API_KEY")
    with pytest.raises(CommandError):
        call_command(
            "certification_credential_set",
            "--organization",
            str(organization.id),
            "--name",
            "ride-booking-test",
            "--env",
            "LIVEKIT_API_KEY",
        )
