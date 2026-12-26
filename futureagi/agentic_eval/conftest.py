"""
conftest.py for agentic_eval tests.

Bootstraps Django before pytest begins collecting test modules.
This must run before any agentic_eval imports so that Django ORM
is ready when test module-level imports execute.
"""

import os
import sys
from pathlib import Path


def pytest_configure(config):
    """Set up Django before test collection begins."""
    # Add the backend root to sys.path so 'tfc.settings' is importable
    backend_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if backend_root not in sys.path:
        sys.path.insert(0, backend_root)

    # "tfc.settings" resolves to the package's near-empty __init__.py, not
    # the real settings module: INSTALLED_APPS silently falls back to
    # Django's global default ([]), so every custom app (including
    # "accounts") is unregistered and any model class defined during import
    # (e.g. accounts.models.audit_log.AuditLog) raises "doesn't declare an
    # explicit app_label and isn't in an application in INSTALLED_APPS."
    # The root suite already uses the real module for this; match it.
    #
    # Configure here, before collection, rather than during plugin loading:
    # the test settings' logging handler must not retain pytest's temporary
    # startup capture stream after that stream has closed.
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.test")

    try:
        import django

        django.setup()
    except RuntimeError:
        pass  # Already set up (e.g. running under the root conftest)
    except Exception:
        # Outside the Docker environment Django settings may be unavailable.
        # Tests that need Django will fail with a clear import error; tests
        # that only mock at the unit level will still pass.
        pass


def pytest_plugin_registered(plugin, manager):
    """Give the bare name ``conftest`` back to the backend root conftest.

    agentic_eval has no ``__init__.py``, so pytest's prepend import mode loads
    this file under the bare module name ``conftest``, the same name as the
    backend root ``futureagi/conftest.py``. When a backend session also
    collects agentic_eval paths, pytest drops the root module from
    ``sys.modules`` and this module takes the name. Backend tests and
    conftests then fail at ``from conftest import WorkspaceAwareAPIClient``
    (and the other shared helpers), because they get this module instead.

    Nothing imports helpers from this module, so as soon as pytest has
    registered it, point the name back at the root module pytest already
    registered. This runs at registration, before pytest imports any other
    conftest or test module. Do not re-import the root conftest: that would
    make a second copy of its client registry and fixtures. When agentic_eval
    runs on its own pytest.ini, the root conftest is not registered and
    nothing changes.
    """
    this_file = Path(__file__).resolve()
    plugin_file = getattr(plugin, "__file__", None)
    if plugin_file is None or Path(plugin_file).resolve() != this_file:
        return
    holder_file = getattr(sys.modules.get("conftest"), "__file__", None)
    if holder_file is None or Path(holder_file).resolve() != this_file:
        return
    root_file = this_file.parents[1] / "conftest.py"
    root = next(
        (
            registered
            for registered in manager.get_plugins()
            if getattr(registered, "__file__", None)
            and Path(registered.__file__).resolve() == root_file
        ),
        None,
    )
    if root is not None:
        sys.modules["conftest"] = root
