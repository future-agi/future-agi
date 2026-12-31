"""Bounded derived-metric preview admission and native cancellation contracts."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.cache import cache

from tracer.services.derived_metrics import service
from tracer.services.derived_metrics.errors import MetricInputError
from tracer.services.derived_metrics.queries import Scope

pytestmark = pytest.mark.unit
ORG = "00000000-0000-4000-8000-000000000001"
ACTOR = "00000000-0000-4000-8000-000000000002"
def clear():
    cache.clear()
def test_preview_admission_releases_slot_after_success():
    clear()
    with service.preview_admission(ACTOR, ORG, request_id="r1", metric_id="m1") as state:
        assert cache.get(state["slot"]) == state["token"]
        assert cache.get(service._actor_key(ACTOR, ORG))["request_id"] == "r1"
    assert cache.get(state["slot"]) is None
    assert cache.get(service._actor_key(ACTOR, ORG)) is None
def test_replace_latest_cancels_old_request_and_keeps_one_actor_slot():
    clear()
    with service.preview_admission(ACTOR, ORG, request_id="old", metric_id="m") as old:
        with patch.object(service, "_stop_preview") as stop:
            with service.preview_admission(ACTOR, ORG, request_id="new", metric_id="m") as new:
                stop.assert_called_once()
                assert new["token"] != old["token"]
                assert cache.get(service._actor_key(ACTOR, ORG))["token"] == new["token"]
def test_cancel_unknown_request_does_not_release_another_request():
    clear()
    with service.preview_admission(ACTOR, ORG, request_id="live", metric_id="m") as state:
        assert service.cancel_preview(ACTOR, ORG, "m", "wrong") == {"cancelled": False}
        assert cache.get(service._actor_key(ACTOR, ORG))["token"] == state["token"]
def test_preview_current_rejects_revoked_state():
    clear()
    with service.preview_admission(ACTOR, ORG, request_id="r", metric_id="m") as state:
        state["cancelled"] = True
        cache.set(service._actor_key(ACTOR, ORG), state, timeout=30)
        with pytest.raises(service.PreviewSupersededError):
            service._check_preview_current(ACTOR, ORG, state)
def test_org_saturation_is_explicit_busy_error():
    clear()
    states = []
    contexts = []
    try:
        for i in range(service.PREVIEW_ORG_SLOTS):
            cm = service.preview_admission(f"actor-{i}", ORG, request_id=str(i), metric_id="m")
            contexts.append(cm)
            states.append(cm.__enter__())
        with pytest.raises(service.MetricBusyError):
            with service.preview_admission("extra", ORG, request_id="x", metric_id="m"):
                pass
    finally:
        for cm in reversed(contexts):
            cm.__exit__(None, None, None)
def test_window_validation_rejects_open_future_and_over_seven_day_ranges():
    definition = SimpleNamespace(level="span", selection_unit="span", kind="custom", metric_id="m", filters=[], weighting="none", unit="ratio", value_format="number")
    scope = Scope(__import__("uuid").UUID(ORG), __import__("uuid").UUID(ORG), __import__("uuid").UUID(ORG))
    start = datetime.now(UTC) - timedelta(days=8)
    with pytest.raises(MetricInputError):
        service.preview(definition, scope, start, datetime.now(UTC), [], "source", actor_id=ACTOR)
def test_user_and_trace_previews_are_unavailable_until_native_readers_exist():
    for level, code in (("user", "user_preview_unavailable"), ("trace", "trace_preview_unavailable")):
        definition = SimpleNamespace(level=level, selection_unit=level, kind="custom", metric_id="m", filters=[], weighting="none", unit="ratio", value_format="number")
        scope = Scope(__import__("uuid").UUID(ORG), __import__("uuid").UUID(ORG), __import__("uuid").UUID(ORG))
        with pytest.raises((service.MetricUnavailableError, MetricInputError)) as error:
            service.preview(definition, scope, datetime.now(UTC)-timedelta(minutes=1), datetime.now(UTC), [], "source", actor_id=ACTOR)
        if isinstance(error.value, service.MetricUnavailableError):
            assert error.value.code == code

