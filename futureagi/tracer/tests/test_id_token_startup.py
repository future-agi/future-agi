import pytest
from django.apps import AppConfig
from django.test import override_settings
from structlog.testing import capture_logs

from tracer.tests.id_tokens import TEST_ID_TOKEN_SECRET


@pytest.mark.parametrize("secret", ["", TEST_ID_TOKEN_SECRET], ids=["unset", "set"])
def test_startup_warns_once_only_for_plain_entity_tokens(secret):
    config = AppConfig.create("tracer")
    with override_settings(ID_TOKEN_SECRET=secret), capture_logs() as logs:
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
