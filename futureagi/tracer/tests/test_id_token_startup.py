import pytest
from django.apps import AppConfig
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings
from structlog.testing import capture_logs

from tracer.tests.id_tokens import TEST_ID_TOKEN_SECRET

REQUIRED_MESSAGE = (
    "ID_TOKEN_SECRET is required (FI_REQUIRE_ID_TOKEN_SECRET is true) but is empty."
)


@pytest.mark.parametrize(
    "secret, required",
    [("", False), (TEST_ID_TOKEN_SECRET, False), (TEST_ID_TOKEN_SECRET, True)],
    ids=["unset", "set", "set-required"],
)
def test_startup_warns_once_only_for_plain_entity_tokens(secret, required):
    config = AppConfig.create("tracer")
    overrides = override_settings(
        ID_TOKEN_SECRET=secret, FI_REQUIRE_ID_TOKEN_SECRET=required
    )
    with overrides, capture_logs() as logs:
        config.ready()
        config.ready()

    warnings = [entry for entry in logs if entry["log_level"] == "warning"]
    if secret:
        assert warnings == []
        assert secret not in str(logs)
    else:
        assert warnings == [
            {
                "event": "ID_TOKEN_SECRET is unset; plain entity tokens will be used.",
                "log_level": "warning",
            }
        ]


@override_settings(ID_TOKEN_SECRET="", FI_REQUIRE_ID_TOKEN_SECRET=True)
def test_startup_refuses_plain_entity_tokens_when_the_id_key_is_required():
    config = AppConfig.create("tracer")
    with capture_logs() as logs:
        for _ in range(2):
            with pytest.raises(ImproperlyConfigured) as refused:
                config.ready()
            assert str(refused.value) == REQUIRED_MESSAGE

    assert [entry for entry in logs if entry["log_level"] == "warning"] == []
