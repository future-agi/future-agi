#!/usr/bin/env python
"""Django's command-line utility for administrative tasks."""

import os
import sys


def main():
    """Run administrative tasks."""
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
    if sys.argv[1:2] == ["retention_report"]:
        # Its output is read by people and scripts. The log goes to the error output
        # from the start on, so the choice is made before the settings are read.
        os.environ.setdefault("LOG_STREAM", "stderr")
    if os.getenv("ENV_TYPE") == "prod":
        pass
    try:
        from django.core.management import execute_from_command_line
    except ImportError as exc:
        raise ImportError(
            "Couldn't import Django. Are you sure it's installed and "
            "available on your PYTHONPATH environment variable? Did you "
            "forget to activate a virtual environment?"
        ) from exc
    from tfc.process_exit import exit_without_finalization

    execute_from_command_line(sys.argv)
    # Only a normal return gets here: SystemExit (including a CommandError's
    # status 1) and other exceptions keep the usual interpreter exit. Native
    # gRPC/Temporal threads can abort finalization after a successful command.
    exit_without_finalization(0)


if __name__ == "__main__":
    main()
