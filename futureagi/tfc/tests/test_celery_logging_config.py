"""Importing tfc.celery re-applies the active settings module's LOGGING.

tfc.celery is imported lazily inside running web and Temporal processes. It
must re-apply the LOGGING of the settings module the process runs with, so the
handlers that module adds survive the import.
"""

import pytest
from django.test import override_settings

import tfc.celery as celery_module

pytestmark = pytest.mark.unit

ACTIVE_LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"active_only": {"class": "logging.NullHandler"}},
    "loggers": {"": {"handlers": ["active_only"], "level": "INFO"}},
}


def test_applies_the_active_settings_logging(monkeypatch):
    applied = []
    monkeypatch.setattr(celery_module, "dictConfig", applied.append)

    with override_settings(TESTING=False, LOGGING=ACTIVE_LOGGING):
        celery_module._apply_django_logging()

    assert applied == [ACTIVE_LOGGING]


def test_skips_the_reapply_under_test_settings(monkeypatch):
    applied = []
    monkeypatch.setattr(celery_module, "dictConfig", applied.append)

    with override_settings(TESTING=True, LOGGING=ACTIVE_LOGGING):
        celery_module._apply_django_logging()

    assert applied == []
