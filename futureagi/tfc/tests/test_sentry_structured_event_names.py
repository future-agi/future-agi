"""Check the titles and diagnostics sent for structured error logs."""

import json
import logging

import pytest
from sentry_sdk.integrations.logging import LoggingIntegration

from model_hub.services.localization_errors import LocalizationFailureCode
from tfc.logging import sentry
from tfc.logging.sentry_payloads import PayloadBoundsIntegration
from tfc.tests.sentry_capture import TEST_DSN, sentry_capture
from tfc.utils.media_tools import MediaToolUnavailable

MARKER = "synthetic detail to omit"


@pytest.mark.parametrize(
    ("name", "diagnostics"),
    [
        ("vapi_configuration_error", {}),
        ("error_localizer_failed", {"failure_code": "budget_exhausted"}),
        ("monitor_slack_failed", {"status_code": 404}),
    ],
)
def test_structured_error_titles_and_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    diagnostics: dict[str, object],
) -> None:
    logger = logging.getLogger("tfc.tests.structured_events")
    monkeypatch.setattr(sentry, "SENTRY_ENABLED", True)
    monkeypatch.setattr(sentry, "SENTRY_DSN", TEST_DSN)
    renderer = sentry.with_sentry_log_fields(
        lambda _logger, _method, fields: json.dumps(fields)
    )
    fields: dict[str, object] = {
        "event": name,
        "detail": MARKER,
        "error_type": MARKER,
        **diagnostics,
    }
    rendered = renderer(logger, "error", fields.copy())
    assert isinstance(rendered, tuple)
    args, kwargs = rendered

    with sentry_capture(
        LoggingIntegration(level=logging.INFO, event_level=logging.ERROR),
        PayloadBoundsIntegration(),
        event_scrubber=sentry._event_scrubber(),
        include_local_variables=False,
    ) as transport:
        logger.error(fields)
        logger.error(args[0], **kwargs)

    assert len(transport.events) == 2
    for event in transport.events:
        assert event["logentry"] == {"message": name}
        assert event.get("extra", {}) == diagnostics
        if name == "vapi_configuration_error":
            assert event["fingerprint"] == ["structured-log", name]
        else:
            assert "fingerprint" not in event
    assert MARKER not in json.dumps(transport.events)


def test_failure_codes_match_the_localizer() -> None:
    codes: set[str] = {code.value for code in LocalizationFailureCode}
    codes.update((MediaToolUnavailable.code, "unexpected_error"))
    assert sentry._LOCALIZATION_FAILURE_CODES == codes
    for code in codes:
        fields = {"failure_code": code}
        assert sentry._diagnostic_fields(fields, grpc_logger=False) == fields


class _StringSubclass(str):
    pass


@pytest.mark.parametrize(
    ("name", "title"),
    [("error_localizer_failed", "error_localizer_failed"), (MARKER, "Structured log")],
)
@pytest.mark.parametrize(
    "code",
    ["unknown_code", MARKER, 404, None, ["timeout"], _StringSubclass("timeout")],
)
def test_unknown_failure_codes_and_free_text_are_dropped(
    name: str, title: str, code: object
) -> None:
    fields = {"event": name, "failure_code": code, "detail": MARKER}
    event = sentry._get_before_send()(
        {"logentry": {"message": fields}, "extra": fields.copy()}, {}
    )
    assert event is not None
    assert event["logentry"] == {"message": title}
    assert event.get("extra", {}) == {}
    assert "fingerprint" not in event
    assert MARKER not in json.dumps(event)
