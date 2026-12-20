"""Default collector service grants ON during pytest runs.

``pytest.ini`` loads this module as a plugin
(``-p tfc.tests.collector_grants_default``) before Django settings or test
modules import, so existing provider-import and observability suites keep
their baseline without modifying ``tfc/settings/test.py`` while capability
and enforcement tests toggle ``COLLECTOR_SERVICE_GRANTS_ENABLED`` via
``override_settings`` or ``monkeypatch`` explicitly.

To run without this plugin:
``pytest -p no:tfc.tests.collector_grants_default``.
"""

from __future__ import annotations

import os

os.environ.setdefault("COLLECTOR_SERVICE_GRANTS_ENABLED", "true")
