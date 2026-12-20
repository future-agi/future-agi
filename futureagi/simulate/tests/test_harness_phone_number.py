import pytest

from simulate.serializers.harness_job import phone_number_error

VALID = [
    "+14155551234",
    "+919123456789",
    "+8613812345678",
    "+5511987654321",
    "+5511912345678",
    "+4915123456789",
    "+6281234567890",
    "+447911123456",
    "+6581234567",
    "+3790123456",
    "+870123456789",
]

INVALID = [
    ("+1415555123", "exactly 10 digits after the +1 country code"),
    ("+141555512345", "exactly 10 digits after the +1 country code"),
    ("+91912345678", "exactly 10 digits after the +91 country code"),
    ("+9191234567890", "exactly 10 digits after the +91 country code"),
    ("+123", "E.164"),
    ("+0123456789", "E.164"),
    ("+1234567890123456", "E.164"),
    ("4155551234", "E.164"),
    ("", "E.164"),
]


@pytest.mark.parametrize("number", VALID)
def test_valid_numbers_are_accepted(number):
    assert phone_number_error(number) is None


@pytest.mark.parametrize("number,reason", INVALID)
def test_invalid_numbers_name_the_reason(number, reason):
    assert reason in phone_number_error(number)


@pytest.mark.parametrize("number", ["+447911123456", "+19005551234", "+18765551234"])
def test_config_change_serializer_refuses_disallowed_destination(settings, number):
    from simulate.serializers.harness_job import HarnessAgentConfigChangeSerializer
    from simulate.services.phone_telephony import PHONE_DESTINATION_NOT_ALLOWED

    settings.PLATFORM_DIAL_ALLOWED_PREFIXES = ["+1"]
    settings.PLATFORM_DIAL_BLOCKED_PREFIXES = ["+1900", "+1876"]

    serializer = HarnessAgentConfigChangeSerializer(data={"phone_number": number})
    assert not serializer.is_valid()
    assert "phone_number" in serializer.errors
    assert serializer.errors["phone_number"][0].code == PHONE_DESTINATION_NOT_ALLOWED


def test_config_change_serializer_accepts_allowed_destination(settings):
    from simulate.serializers.harness_job import HarnessAgentConfigChangeSerializer

    settings.PLATFORM_DIAL_ALLOWED_PREFIXES = ["+1"]
    settings.PLATFORM_DIAL_BLOCKED_PREFIXES = ["+1900", "+1876"]

    serializer = HarnessAgentConfigChangeSerializer(
        data={"phone_number": "+14155551234"}
    )
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["phone_number"] == "+14155551234"


def test_connected_agent_config_uses_strict_e164_min_length():
    from simulate.services.connected_agent_config import (
        ConnectionFieldError,
        validate_connection,
    )

    with pytest.raises(ConnectionFieldError) as excinfo:
        validate_connection(
            "phone",
            {
                "phone_number": "+1234",
                "target_system_prompt": "You handle bookings.",
            },
        )
    assert excinfo.value.code == "phone_number_invalid"
