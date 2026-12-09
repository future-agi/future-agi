"""OTLP forwarding r4: DNS on the save path runs under the test deadline."""

from unittest.mock import patch

import pytest

from tracer.services import otlp_forwarding as svc


def test_saving_an_endpoint_resolves_dns_under_the_test_deadline():
    with patch.object(svc, "resolve_public_addresses") as resolve:
        svc.validate_endpoint_url("https://collector.example/v1/traces")
    resolve.assert_called_once_with(
        "https://collector.example/v1/traces", timeout=svc.TEST_TIMEOUT_SECONDS
    )


def test_a_save_path_dns_stall_is_rejected_by_the_deadline():
    seen = []

    def stalled(host, port, timeout):
        seen.append(timeout)
        raise TimeoutError("dns deadline")

    with patch.object(svc, "_getaddrinfo", side_effect=stalled):
        with pytest.raises(svc.EndpointRejected, match="in time"):
            svc.validate_endpoint_url("https://collector.example/v1/traces")
    assert seen == [svc.TEST_TIMEOUT_SECONDS]
