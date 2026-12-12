from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from django.test import override_settings

from simulate.services.harness_alk_features import (
    ALK_FEATURE_SETTINGS,
    alk_features,
)

ALL_OFF_SETTINGS = {
    "HARNESS_ALK_LIVE_SCHEMA_ENABLED": False,
    "HARNESS_ALK_INSTALL_LADDER_ENABLED": False,
    "HARNESS_ALK_OBSERVE_LAUNCH_ENABLED": False,
    "HARNESS_ALK_OBSERVE_REQUEST_SHAPE_ENABLED": False,
    "HARNESS_ALK_FEATURE_ORG_IDS": frozenset(),
}


def _fake_job(organization_id: object = None) -> SimpleNamespace:
    return SimpleNamespace(organization_id=organization_id)


def test_defaults_are_all_on_and_org_allowlist_is_empty(settings):
    from tfc.settings import settings as runtime_settings

    assert set(ALK_FEATURE_SETTINGS) == {
        "live_schema",
        "install_ladder",
        "observe_launch",
        "observe_request_shape",
    }
    for setting_name in ALK_FEATURE_SETTINGS.values():
        assert getattr(runtime_settings, setting_name) is True
    assert settings.HARNESS_ALK_FEATURE_ORG_IDS == frozenset()


def test_alk_feature_settings_mapping_is_immutable():
    with pytest.raises(TypeError):
        ALK_FEATURE_SETTINGS["extra"] = "HARNESS_ALK_EXTRA_ENABLED"  # type: ignore[index]


@override_settings(**ALL_OFF_SETTINGS)
def test_all_off_returns_empty_dict():
    job = _fake_job(uuid.uuid4())
    assert alk_features(job) == {}


@override_settings(**ALL_OFF_SETTINGS)
def test_all_off_returns_empty_dict_even_when_org_is_allowlisted():
    org_id = uuid.uuid4()
    with override_settings(HARNESS_ALK_FEATURE_ORG_IDS=frozenset({str(org_id)})):
        assert alk_features(_fake_job(org_id)) == {}


@pytest.mark.parametrize(
    ("feature_name", "setting_name"),
    list(ALK_FEATURE_SETTINGS.items()),
)
def test_each_flag_alone_enables_only_that_key(feature_name: str, setting_name: str):
    job = _fake_job(uuid.uuid4())
    with override_settings(**{**ALL_OFF_SETTINGS, setting_name: True}):
        result = alk_features(job)
    assert result == {feature_name: True}
    assert all(value is True for value in result.values())


def test_multiple_flags_return_only_enabled_keys():
    job = _fake_job(uuid.uuid4())
    with override_settings(
        **{
            **ALL_OFF_SETTINGS,
            "HARNESS_ALK_LIVE_SCHEMA_ENABLED": True,
            "HARNESS_ALK_OBSERVE_REQUEST_SHAPE_ENABLED": True,
        }
    ):
        assert alk_features(job) == {
            "live_schema": True,
            "observe_request_shape": True,
        }


def test_org_allowlist_includes_matching_org_and_excludes_others():
    allowed_org = uuid.uuid4()
    other_org = uuid.uuid4()
    with override_settings(
        **{
            **ALL_OFF_SETTINGS,
            "HARNESS_ALK_LIVE_SCHEMA_ENABLED": True,
            "HARNESS_ALK_FEATURE_ORG_IDS": frozenset({str(allowed_org)}),
        }
    ):
        assert alk_features(_fake_job(allowed_org)) == {"live_schema": True}
        assert alk_features(_fake_job(other_org)) == {}


def test_org_allowlist_normalizes_csv_whitespace_empty_tokens_and_uuid_forms():
    allowed_org = uuid.uuid4()
    second_org = uuid.uuid4()
    other_org = uuid.uuid4()
    csv_value = f" , {str(allowed_org).upper()} , , {second_org.hex} ,  "
    with override_settings(
        **{
            **ALL_OFF_SETTINGS,
            "HARNESS_ALK_INSTALL_LADDER_ENABLED": True,
            "HARNESS_ALK_FEATURE_ORG_IDS": csv_value,
        }
    ):
        assert alk_features(_fake_job(allowed_org)) == {"install_ladder": True}
        assert alk_features(_fake_job(str(allowed_org))) == {"install_ladder": True}
        assert alk_features(_fake_job(second_org)) == {"install_ladder": True}
        assert alk_features(_fake_job(other_org)) == {}


def test_org_allowlist_accepts_uuid_objects_and_whitespace_only_csv_means_all_orgs():
    org_id = uuid.uuid4()
    with override_settings(
        **{
            **ALL_OFF_SETTINGS,
            "HARNESS_ALK_OBSERVE_LAUNCH_ENABLED": True,
            "HARNESS_ALK_FEATURE_ORG_IDS": [org_id, "   ", ""],
        }
    ):
        assert alk_features(_fake_job(org_id)) == {"observe_launch": True}
        assert alk_features(_fake_job(uuid.uuid4())) == {}

    with override_settings(
        **{
            **ALL_OFF_SETTINGS,
            "HARNESS_ALK_OBSERVE_LAUNCH_ENABLED": True,
            "HARNESS_ALK_FEATURE_ORG_IDS": " ,  , ",
        }
    ):
        assert alk_features(_fake_job(uuid.uuid4())) == {"observe_launch": True}


def test_non_empty_allowlist_fails_closed_when_job_has_no_org_id():
    with override_settings(
        **{
            **ALL_OFF_SETTINGS,
            "HARNESS_ALK_LIVE_SCHEMA_ENABLED": True,
            "HARNESS_ALK_FEATURE_ORG_IDS": frozenset({str(uuid.uuid4())}),
        }
    ):
        assert alk_features(_fake_job(None)) == {}
        assert alk_features(SimpleNamespace()) == {}


def test_job_org_id_falls_back_to_organization_relation_id():
    org_id = uuid.uuid4()
    job = SimpleNamespace(organization=SimpleNamespace(id=org_id))
    with override_settings(
        **{
            **ALL_OFF_SETTINGS,
            "HARNESS_ALK_LIVE_SCHEMA_ENABLED": True,
            "HARNESS_ALK_FEATURE_ORG_IDS": frozenset({str(org_id)}),
        }
    ):
        assert alk_features(job) == {"live_schema": True}
