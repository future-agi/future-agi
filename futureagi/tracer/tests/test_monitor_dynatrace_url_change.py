"""A new Dynatrace environment URL needs the API token typed again."""

from types import SimpleNamespace

import pytest
from rest_framework import serializers

from tracer.models.monitor import mask_delivery_credential
from tracer.serializers.monitor import UserAlertMonitorSerializer

STORED = "dt0c01.PUBLIC.TOKENSECRET554433"
OLD_URL = "https://env999.live.dynatrace.com"
NEW_URL = "https://other.example.net"


def _serializer(payload, token=STORED, url=OLD_URL):
    instance = SimpleNamespace(
        dynatrace_api_token=token, dynatrace_environment_url=url
    )
    return UserAlertMonitorSerializer(instance=instance, data=payload, partial=True)


def _check(payload, validated, **kwargs):
    _serializer(payload, **kwargs)._require_token_for_new_dynatrace_url(validated)


def test_new_url_without_token_is_refused():
    payload = {"dynatrace_environment_url": NEW_URL}
    validated = {"dynatrace_environment_url": NEW_URL}
    with pytest.raises(serializers.ValidationError) as err:
        _check(payload, validated)
    assert "dynatrace_api_token" in err.value.detail


def test_new_url_with_masked_token_is_refused():
    masked = mask_delivery_credential(STORED)
    payload = {"dynatrace_environment_url": NEW_URL, "dynatrace_api_token": masked}
    validated = {"dynatrace_environment_url": NEW_URL, "dynatrace_api_token": STORED}
    with pytest.raises(serializers.ValidationError):
        _check(payload, validated)


def test_new_url_with_blank_spaces_token_is_refused():
    payload = {"dynatrace_environment_url": NEW_URL, "dynatrace_api_token": "   "}
    validated = {"dynatrace_environment_url": NEW_URL, "dynatrace_api_token": STORED}
    with pytest.raises(serializers.ValidationError):
        _check(payload, validated)


def test_same_url_with_trailing_slash_keeps_the_token():
    payload = {"dynatrace_environment_url": OLD_URL + "/"}
    _check(payload, {"dynatrace_environment_url": OLD_URL + "/"})


def test_new_url_with_a_typed_token_is_accepted():
    payload = {"dynatrace_environment_url": NEW_URL, "dynatrace_api_token": "dt-new"}
    validated = {"dynatrace_environment_url": NEW_URL, "dynatrace_api_token": "dt-new"}
    _check(payload, validated)


def test_new_url_with_the_same_typed_token_is_accepted():
    payload = {"dynatrace_environment_url": NEW_URL, "dynatrace_api_token": STORED}
    validated = {"dynatrace_environment_url": NEW_URL, "dynatrace_api_token": STORED}
    _check(payload, validated)


def test_clearing_the_token_with_a_new_url_is_accepted():
    payload = {"dynatrace_environment_url": NEW_URL, "dynatrace_api_token": ""}
    validated = {"dynatrace_environment_url": NEW_URL, "dynatrace_api_token": ""}
    _check(payload, validated)


def test_no_stored_token_needs_nothing():
    payload = {"dynatrace_environment_url": NEW_URL}
    _check(payload, {"dynatrace_environment_url": NEW_URL}, token="")
