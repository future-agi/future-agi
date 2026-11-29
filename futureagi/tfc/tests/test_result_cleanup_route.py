"""Beat's cleanup task must reach the queue the deployment consumes."""

import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.unit
@pytest.mark.parametrize(
    "deployment,queue", [("US", "default"), ("EU", "default"), ("", "celery")]
)
def test_result_cleanup_routes_to_worker_queue(deployment, queue):
    # Load deployment-dependent settings and Celery's cached router afresh.
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from celery import Celery; "
            "from tfc.settings import settings; "
            "celery_app = Celery(set_as_current=False); "
            "celery_app.config_from_object(settings, namespace='CELERY'); "
            "route = celery_app.amqp.router.route; "
            "print(route({}, 'celery.backend_cleanup')['queue'].name, "
            "route({}, 'unrelated.task')['queue'].name)",
        ],
        cwd=Path(__file__).resolve().parents[2],
        env={
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "tfc.settings.settings",
            "CLOUD_DEPLOYMENT": deployment,
            "CELERY_BROKER_URL": "redis://localhost/0",
        },
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-1] == f"{queue} celery"
