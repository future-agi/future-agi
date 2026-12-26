"""Switches that are on unless a deployment turns them off.

A switch read here is on while its environment variable is unset or blank.
Once the variable holds a value, only "true", "1", "yes" or "on" (in any case)
keeps the switch on, so "false", "0", "off" or a typo turns it off. The
variable is read here: the settings module does not define these switches.

A settings override (a test's override_settings or settings fixture) decides
before the variable, and only an actual True keeps the switch on.
"""

import os

from django.conf import UserSettingsHolder, settings


def _overridden(name: str) -> bool:
    holder = getattr(settings, "_wrapped", None)
    while isinstance(holder, UserSettingsHolder):
        if name in holder.__dict__ or name in holder.__dict__.get("_deleted", ()):
            return True
        holder = holder.default_settings
    return False


def on_unless_turned_off(name: str) -> bool:
    """True unless the deployment or a settings override turns ``name`` off."""

    if _overridden(name):
        return getattr(settings, name, False) is True
    value = os.environ.get(name, "").strip().lower()
    return not value or value in {"1", "true", "yes", "on"}
