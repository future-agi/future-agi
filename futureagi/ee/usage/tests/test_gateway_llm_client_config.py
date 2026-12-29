"""Cloud gateway config: the in-network default must be the container port.

The gateway listens on 8080 inside the network (compose maps host 8090 ->
8080; the k8s service is 8080). 8090 is refused container-to-container.
"""

import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from ee.usage.services.gateway_llm_client import _resolve_gateway_config


def test_cloud_default_gateway_url_uses_the_container_port():
    with patch(
        "ee.usage.services.gateway_llm_client._get_setting",
        side_effect=lambda name, default="": {
            "AGENTCC_INTERNAL_API_KEY": "internal-key",
        }.get(name, default),
    ):
        base_url, api_key, mode = _resolve_gateway_config()

    assert mode == "cloud"
    assert base_url == "http://agentcc-gateway:8080"
    assert api_key == "internal-key"


def test_managed_mock_probe_constructs_and_reuses_installed_gateway_client():
    # The attestation runs without Django settings and installs a process-wide
    # socket audit hook. Keep both conditions isolated from the pytest process.
    root = Path(__file__).resolve().parents[4]
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "from pathlib import Path\n"
            "from runpy import run_path\n"
            "probe = run_path('e2e/lib/managed-mock-background.py')\n"
            "source = Path('futureagi/ee/usage/services/gateway_llm_client.py')\n"
            "probe['construct_gateway'](source.read_text())",
        ],
        cwd=root,
        env={"AGENTCC_INTERNAL_API_KEY": "internal-key"},
        check=True,
        timeout=30,
    )
