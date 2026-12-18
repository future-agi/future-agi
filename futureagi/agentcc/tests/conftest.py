import ipaddress
import socket
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture(autouse=True)
def _allow_gateway_ee_features_in_agentcc_tests(monkeypatch):
    """Allow DATA_MASKING and PROTECT through tfc.ee_gating for gateway unit tests.

    Tests that exercise OSS/EE gating explicitly test the capability service or
    patch ``check_ee_feature``.
    """
    from agentcc.views import guardrail_policy
    from tfc import ee_gating

    real_check = ee_gating.check_ee_feature
    allowed = {
        ee_gating.EEFeature.AUDIT_LOGS.value,
        ee_gating.EEFeature.DATA_MASKING.value,
        ee_gating.EEFeature.PROTECT.value,
    }

    def _check(feature, *args, **kwargs):
        if ee_gating._feature_name(feature) in allowed:
            return None
        return real_check(feature, *args, **kwargs)

    monkeypatch.setattr(ee_gating, "check_ee_feature", _check)
    monkeypatch.setattr(guardrail_policy, "check_ee_feature", _check)


@pytest.fixture(autouse=True)
def _email_alert_worker_is_serving(monkeypatch):
    """Listing email alerts asks Temporal whether a worker sends them; answer
    yes so API tests do not wait on a Temporal server. The worker status tests
    patch it themselves."""
    monkeypatch.setattr(
        "agentcc.views.email_alert.alert_email_worker_available", lambda: True
    )


@pytest.fixture
def empty_metadata_properties():
    """Keep config-only unit tests independent of the stored metadata schema."""
    with patch(
        "agentcc.services.config_push._load_metadata_properties", return_value=[]
    ):
        yield


@pytest.fixture
def provider_dns():
    """Stub the DNS lookups url_safety makes: ``provider_dns(answers)``.

    IP literals resolve to themselves, the names in ``answers`` to their
    addresses, and ``*.invalid`` fails. Any other name fails as well, unless
    ``passthrough`` sends it to the real resolver, for request tests that
    also reach localhost and the test services. Lookups for ``localhost``
    with an explicit port (such as Postgres connections opened during
    fixture setup) always pass through so stubbing ``socket.getaddrinfo``
    does not break local test services. Returns a mock of the lookups the
    stub answered, which leaves out the ones passed on.
    """
    real_getaddrinfo = socket.getaddrinfo
    answered = MagicMock()

    def install(answers, *, passthrough=False):
        def fake_getaddrinfo(host, port=None, *args, **kwargs):
            if host == "localhost" and port is not None:
                return real_getaddrinfo(host, port, *args, **kwargs)
            try:
                addrs = [str(ipaddress.ip_address(host))]
            except ValueError:
                known = isinstance(host, str) and host in answers
                invalid = isinstance(host, str) and host.endswith(".invalid")
                if passthrough and not known and not invalid:
                    return real_getaddrinfo(host, port, *args, **kwargs)
                if not known:
                    answered(host, port, *args, **kwargs)
                    raise socket.gaierror(socket.EAI_NONAME, "no such host") from None
                addrs = answers[host]
            answered(host, port, *args, **kwargs)
            return [
                (
                    socket.AF_INET6 if ":" in addr else socket.AF_INET,
                    socket.SOCK_STREAM,
                    socket.IPPROTO_TCP,
                    "",
                    (addr, 0),
                )
                for addr in addrs
            ]

        stack.enter_context(
            patch("agentcc.services.url_safety.socket.getaddrinfo", fake_getaddrinfo)
        )
        return answered

    with ExitStack() as stack:
        yield install
