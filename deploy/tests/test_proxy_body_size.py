"""The UI proxies accept the uploads the UI still offers.

The app lets users replace media up to 1 GB, upload 50 MB ground-truth files
and 20 MB audio, so no proxy in front of it may cap request bodies lower.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

ONE_GB = 1024**3
UNITS = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3}


def _bytes(value: str) -> float:
    match = re.fullmatch(r"(\d+)([kKmMgG]?)", value.strip())
    if not match:
        raise AssertionError(f"unparsed body size {value!r}")
    n = int(match.group(1))
    if n == 0:
        return float("inf")  # nginx: 0 disables the check
    return n * UNITS[match.group(2).lower()]


def _nginx_caps(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    return re.findall(r"client_max_body_size\s+([^;$]+);", text)


class ProxyBodySizeTests(unittest.TestCase):
    def test_ui_nginx_configs_allow_1g_bodies(self):
        for rel in (
            "deploy/standalone/nginx.conf",
            "frontend/nginx.conf",
            "deploy/helm/futureagi/templates/frontend/configmap.yaml",
        ):
            caps = _nginx_caps(ROOT / rel)
            self.assertTrue(caps, f"{rel}: no client_max_body_size")
            for cap in caps:
                self.assertGreaterEqual(_bytes(cap), ONE_GB, f"{rel}: {cap}")

    def test_dev_api_proxy_keeps_backend_request_size(self):
        rel = "deploy/dev-api-proxy/default.conf.template"
        # The OTLP route's ${...} limit is excluded by the pattern on purpose.
        caps = _nginx_caps(ROOT / rel)
        self.assertGreaterEqual(len(caps), 3, rel)
        for cap in caps:
            self.assertGreaterEqual(_bytes(cap), ONE_GB, f"{rel}: {cap}")

    def test_helm_ingress_example_allows_1g_bodies(self):
        text = (ROOT / "deploy/helm/futureagi/examples/ingress.yaml").read_text(
            encoding="utf-8"
        )
        match = re.search(r"proxy-body-size:\s*(\S+)", text)
        self.assertIsNotNone(match)
        self.assertGreaterEqual(_bytes(match.group(1)), ONE_GB)


if __name__ == "__main__":
    unittest.main()
