"""Client address resolution through configured proxies (AUTH_TRUSTED_PROXY_CIDRS).

With the setting empty, every caller resolves exactly as before. With it set,
every caller takes the client address from X-Forwarded-For only through the
listed proxies.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
import structlog
from django.core.cache import cache
from django.http import HttpResponse
from rest_framework.test import APIRequestFactory
from structlog.contextvars import bind_contextvars, clear_contextvars, merge_contextvars
from structlog.testing import LogCapture, capture_logs

from accounts import authentication
from accounts.views.two_factor_views import TOTPRateThrottle
from mcp_server.throttles import client_ident
from simulate.views.harness_github_webhook import _WebhookThrottle
from tfc.middleware.auth_monitoring import AuthMonitoringMiddleware
from tfc.telemetry.middleware import OTelContextMiddleware
from tfc.utils import client_ip
from tfc.utils.general_methods import GeneralMethods

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def isolated_cache(settings):
    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "client-ip-proxy-chain",
        }
    }
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(autouse=True)
def empty_summary_window(monkeypatch):
    # The summary is per process: start each test with an empty window.
    monkeypatch.setattr(client_ip, "_window", client_ip._new_window())


def _request(peer, forwarded="", real_ip=None):
    meta = {"REMOTE_ADDR": peer, "HTTP_X_FORWARDED_FOR": forwarded}
    if real_ip is not None:
        meta["HTTP_X_REAL_IP"] = real_ip
    return SimpleNamespace(META=meta, user=None, auth=None)


def _anonymous_throttle_ident(throttle_class, request):
    # The DRF throttles key anonymous requests on get_ident.
    return throttle_class().get_ident(request)


CALLERS = {
    "authentication": lambda r: authentication.get_client_ip(r)[0],
    "monitoring": lambda r: AuthMonitoringMiddleware(
        lambda _: HttpResponse()
    ).get_client_ip(r),
    "mcp": client_ident,
    "general_methods": lambda r: GeneralMethods().get_client_ip(r),
    "telemetry": lambda r: OTelContextMiddleware(
        lambda _: HttpResponse()
    )._get_client_ip(r),
    "webhook": lambda r: _anonymous_throttle_ident(_WebhookThrottle, r),
    "totp": lambda r: _anonymous_throttle_ident(TOTPRateThrottle, r),
}


# --- configured -----------------------------------------------------------


@pytest.mark.parametrize("caller", sorted(CALLERS))
@pytest.mark.parametrize(
    "trusted,peer,forwarded,expected",
    [
        (["10.0.0.0/24"], "10.0.0.1", "6.6.6.6, 8.8.8.8, 10.0.0.2", "8.8.8.8"),
        (
            ["10.0.0.0/24"],
            "10.0.0.1",
            "2001:4860:4860::8888, 10.0.0.2",
            "2001:4860:4860::8888",
        ),
        (["10.0.0.0/24"], "10.0.0.1", "bad.ip.addr.999", "10.0.0.1"),
        (["10.0.0.0/24"], "10.0.0.1", "", "10.0.0.1"),
        ("10.0.0.0/24, 192.168.0.0/16", "10.0.0.1", "1.1.1.1, 192.168.1.2", "1.1.1.1"),
        (
            ["fd00::/64"],
            "fd00::1",
            "2001:4860:4860::8888, fd00::2",
            "2001:4860:4860::8888",
        ),
        # A connection from an unlisted address is keyed on that address.
        (["10.0.0.0/24"], "8.8.8.8", "1.1.1.1, 10.0.0.2", "8.8.8.8"),
        (["10.0.0.0/24"], "10.0.0.1", "1.1.1.1, fe80::1%eth0", "10.0.0.1"),
        # A malformed rightmost entry keeps the connection's own address.
        (["10.0.0.0/24"], "10.0.0.1", "1.1.1.1," * 21, "10.0.0.1"),
        # Only the rightmost entries are walked, however long the header.
        (["10.0.0.0/24"], "10.0.0.1", ", ".join(["1.1.1.1"] * 21), "1.1.1.1"),
        (
            ["10.0.0.0/24"],
            "10.0.0.1",
            "6.6.6.6, " * 30 + "8.8.8.8, 10.0.0.2",
            "8.8.8.8",
        ),
        (["10.0.0.0/24"], "10.0.0.1", "1.1.1.1" + " " * 2048, "1.1.1.1"),
        # An entry that does not parse turns the whole list off.
        (["not-a-network"], "10.0.0.1", "1.1.1.1", "10.0.0.1"),
    ],
)
def test_every_caller_reads_forwarded_addresses_only_through_listed_proxies(
    settings, caller, trusted, peer, forwarded, expected
):
    settings.AUTH_TRUSTED_PROXY_CIDRS = trusted
    assert CALLERS[caller](_request(peer, forwarded)) == expected


@pytest.mark.parametrize("caller", sorted(CALLERS))
def test_configured_callers_ignore_x_real_ip(settings, caller):
    settings.AUTH_TRUSTED_PROXY_CIDRS = "10.0.0.0/24"
    request = _request("8.8.8.8", "", real_ip="1.1.1.1")
    assert CALLERS[caller](request) == "8.8.8.8"


@pytest.mark.parametrize(
    "peer,forwarded,expected",
    [
        ("::ffff:10.0.0.1", "198.51.100.10", "198.51.100.10"),
        ("::ffff:10.0.0.1", "198.51.100.10, ::ffff:10.0.0.2", "198.51.100.10"),
        ("10.0.0.1", "not-an-ip, 198.51.100.10, 10.0.0.2", "198.51.100.10"),
        ("10.0.0.1", "fe80::1%eth0, 198.51.100.10", "198.51.100.10"),
        ("10.0.0.1", "198.51.100.10, broken, 10.0.0.2", "10.0.0.1"),
        ("::ffff:198.51.100.10", "1.1.1.1", "198.51.100.10"),
        ("10.0.0.1", "::ffff:198.51.100.10, 10.0.0.2", "198.51.100.10"),
    ],
)
def test_walk_only_the_listed_suffix(settings, peer, forwarded, expected):
    settings.AUTH_TRUSTED_PROXY_CIDRS = ["10.0.0.0/24"]
    assert client_ip.get_client_ip(_request(peer, forwarded))[0] == expected


@pytest.mark.parametrize(
    "configured,peer,expected",
    [
        ("::ffff:10.0.0.0/120", "10.0.0.7", "198.51.100.10"),
        ("::ffff:10.0.0.0/120", "10.0.1.7", "10.0.1.7"),
        ("::/0", "10.0.0.7", "198.51.100.10"),
    ],
)
def test_mapped_ranges_match_their_ipv4_peers(settings, configured, peer, expected):
    settings.AUTH_TRUSTED_PROXY_CIDRS = configured
    assert client_ip.get_client_ip(_request(peer, "198.51.100.10"))[0] == expected


def test_parsed_networks_reused_and_configuration_changes_take_effect(settings):
    settings.AUTH_TRUSTED_PROXY_CIDRS = ["10.77.0.0/24"]
    request = _request("10.77.0.1", "198.51.100.10")
    with patch.object(
        client_ip.ipaddress, "ip_network", wraps=client_ip.ipaddress.ip_network
    ) as parse:
        for _ in range(5):
            assert client_ip.get_client_ip(request)[0] == "198.51.100.10"
        assert parse.call_count == 1
        settings.AUTH_TRUSTED_PROXY_CIDRS = ["10.78.0.0/24"]
        assert client_ip.get_client_ip(request)[0] == "10.77.0.1"


@pytest.mark.parametrize("configured", [7, [None], [["10.0.0.0/24"]], ["bad"]])
def test_unparseable_configuration_trusts_no_proxy(settings, configured):
    settings.AUTH_TRUSTED_PROXY_CIDRS = configured
    assert client_ip.trusted_proxies_configured()
    assert client_ip.trusted_proxy_networks() == ()
    request = _request("10.0.0.1", "198.51.100.10")
    assert client_ip.get_client_ip(request) == ("10.0.0.1", False)


@pytest.mark.parametrize(
    "peer,routable",
    [
        ("8.8.8.8", True),
        ("2001:4860:4860::8888", True),
        ("10.0.0.1", False),
        ("192.168.4.4", False),
        ("invalid", False),
    ],
)
def test_configured_routability_keeps_the_private_ipv4_rule(settings, peer, routable):
    settings.AUTH_TRUSTED_PROXY_CIDRS = "172.31.0.0/16"
    assert client_ip.get_client_ip(_request(peer))[1] is routable


# A Google Cloud load balancer connects from its proxy ranges and sends
# "X-Forwarded-For: <client>, <load balancer address>".
GOOGLE_CIDRS = "35.191.0.0/16,130.211.0.0/22"
GOOGLE_PEERS = ["35.191.24.7", "130.211.2.8"]
LB_ADDRESS = "34.120.0.10"


@pytest.mark.parametrize("peer", GOOGLE_PEERS)
@pytest.mark.parametrize("caller", sorted(CALLERS))
@pytest.mark.parametrize("prefix", ["", "6.6.6.6, ", "6.6.6.6, " * 25])
def test_load_balancer_chain_resolves_the_client_for_every_caller(
    settings, peer, caller, prefix
):
    settings.AUTH_TRUSTED_PROXY_CIDRS = f"{GOOGLE_CIDRS},{LB_ADDRESS}/32"
    request = _request(peer, f"{prefix}198.51.100.23, {LB_ADDRESS}")
    assert CALLERS[caller](request) == "198.51.100.23"


@pytest.mark.parametrize("peer", GOOGLE_PEERS)
def test_load_balancer_address_must_be_listed_to_reach_the_client(settings, peer):
    settings.AUTH_TRUSTED_PROXY_CIDRS = GOOGLE_CIDRS
    request = _request(peer, f"198.51.100.23, {LB_ADDRESS}")
    assert client_ip.get_client_ip(request)[0] == LB_ADDRESS


@pytest.mark.parametrize("forwarded", ["198.51.100.99", f"198.51.100.23, {LB_ADDRESS}"])
def test_direct_connection_keeps_its_own_address(settings, forwarded):
    settings.AUTH_TRUSTED_PROXY_CIDRS = f"{GOOGLE_CIDRS},{LB_ADDRESS}/32"
    request = _request("10.8.0.5", forwarded)
    assert client_ip.get_client_ip(request)[0] == "10.8.0.5"


def test_activation_limit_counts_one_connection_once_whatever_the_header(settings):
    """The activation limit keys on the resolved address, so varying the
    header on one connection still uses one budget."""
    from accounts.views.signup import activate_account

    settings.AUTH_TRUSTED_PROXY_CIDRS = "10.0.0.0/24"
    factory = APIRequestFactory()
    statuses = []
    with patch("accounts.views.signup.is_oss", return_value=False):
        for i in range(11):
            request = factory.get(
                "/accounts/activate/x/y/",
                REMOTE_ADDR="8.8.4.4",
                HTTP_X_FORWARDED_FOR=f"198.51.100.{i + 1}",
            )
            statuses.append(activate_account(request, "x", "y").status_code)
    assert statuses[-1] == 429
    assert 429 not in statuses[:-1]
    assert cache.get("activate_account_rate:8.8.4.4") == 10


def test_activation_limit_keys_on_the_client_behind_a_listed_proxy(settings):
    from accounts.views.signup import activate_account

    settings.AUTH_TRUSTED_PROXY_CIDRS = "10.0.0.0/24"
    request = APIRequestFactory().get(
        "/accounts/activate/x/y/",
        REMOTE_ADDR="10.0.0.1",
        HTTP_X_FORWARDED_FOR="198.51.100.7, 10.0.0.2",
    )
    with patch("accounts.views.signup.is_oss", return_value=False):
        activate_account(request, "x", "y")
    assert cache.get("activate_account_rate:198.51.100.7") == 1


# --- resolution summary ------------------------------------------------------

SUMMARY_FIELDS = {"calls", "distinct", "distinct_at_cap", "top_share", "proxy_share"}


@pytest.fixture
def summary_clock(monkeypatch):
    # A clock the test moves and a logger that follows the current config.
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(client_ip, "_monotonic", lambda: clock.now)
    monkeypatch.setattr(client_ip, "logger", structlog.get_logger("tfc.client_ip"))
    return clock


def _summaries(records):
    return [r for r in records if r["event"].startswith("client_ip_resolution_")]


def _end_window(clock, request):
    # A window ends on the first counted resolution after it.
    clock.now += client_ip._SUMMARY_WINDOW
    with capture_logs() as records:
        client_ip.get_client_ip(request)
    return _summaries(records)


def test_resolution_collapsed_on_one_address_logs_a_warning(settings, summary_clock):
    # The list misses the load balancer, so every client resolves to it.
    settings.AUTH_TRUSTED_PROXY_CIDRS = "10.0.0.0/24"
    for i in range(1000):
        request = _request("10.0.0.1", f"198.51.100.{i % 250 + 1}, 203.0.113.10")
        assert client_ip.get_client_ip(request)[0] == "203.0.113.10"
    trigger = _request("10.0.0.1", "198.51.100.1, 203.0.113.10")
    records = _end_window(summary_clock, trigger)
    assert records == [
        {
            "event": "client_ip_resolution_concentrated",
            "log_level": "warning",
            "calls": 1000,
            "distinct": 1,
            "distinct_at_cap": False,
            "top_share": 1.0,
            "proxy_share": 0.0,
        }
    ]
    assert "203.0.113" not in repr(records)
    assert "198.51.100" not in repr(records)


def test_resolution_across_many_clients_logs_an_info_summary(settings, summary_clock):
    settings.AUTH_TRUSTED_PROXY_CIDRS = "10.0.0.0/24"
    clients = [
        address
        for i in range(1, 241)
        for address in (
            f"198.51.100.{i}",
            f"203.0.113.{i}",
            f"192.0.2.{i}",
            f"2001:db8::{i:x}",
        )
    ]
    for client in clients:
        client_ip.get_client_ip(_request("10.0.0.1", f"{client}, 10.0.0.2"))
    # Listed and loopback results count toward proxy_share.
    for _ in range(20):
        client_ip.get_client_ip(_request("10.0.0.1", "10.0.0.2"))
        client_ip.get_client_ip(_request("10.0.0.1", "127.0.0.1"))
    records = _end_window(summary_clock, _request("10.0.0.1", "192.0.2.1"))
    assert records == [
        {
            "event": "client_ip_resolution_summary",
            "log_level": "info",
            "calls": 1000,
            "distinct": 962,
            "distinct_at_cap": False,
            "top_share": 0.02,
            "proxy_share": 0.04,
        }
    ]


INFO = ("client_ip_resolution_summary", "info")
WARNING = ("client_ip_resolution_concentrated", "warning")


def _resolve_through_listed_proxy(client):
    return client_ip.get_client_ip(_request("10.0.0.1", f"{client}, 10.0.0.2"))[0]


def _level(record):
    return record["event"], record["log_level"]


@pytest.mark.parametrize("calls,expected", [(999, INFO), (1000, WARNING)])
def test_warning_starts_at_the_call_floor(settings, summary_clock, calls, expected):
    settings.AUTH_TRUSTED_PROXY_CIDRS = "10.0.0.0/24"
    for _ in range(calls):
        assert _resolve_through_listed_proxy("203.0.113.10") == "203.0.113.10"
    records = _end_window(summary_clock, _request("10.0.0.1", "192.0.2.1"))
    assert len(records) == 1
    assert _level(records[0]) == expected
    assert records[0]["calls"] == calls
    assert records[0]["distinct"] == 1
    assert records[0]["top_share"] == 1.0


@pytest.mark.parametrize("addresses,expected", [(3, WARNING), (4, INFO)])
def test_distinct_count_threshold(settings, summary_clock, addresses, expected):
    settings.AUTH_TRUSTED_PROXY_CIDRS = "10.0.0.0/24"
    for i in range(1000):
        _resolve_through_listed_proxy(f"203.0.113.{i % addresses + 1}")
    records = _end_window(summary_clock, _request("10.0.0.1", "192.0.2.1"))
    assert len(records) == 1
    assert _level(records[0]) == expected
    assert records[0]["distinct"] == addresses
    # Only the distinct count decides: no address and no proxy share is high.
    assert records[0]["top_share"] < 0.8
    assert records[0]["proxy_share"] == 0.0


@pytest.mark.parametrize("top,expected", [(800, WARNING), (790, INFO)])
def test_one_dominant_address_among_many_logs_a_warning(
    settings, summary_clock, top, expected
):
    settings.AUTH_TRUSTED_PROXY_CIDRS = "10.0.0.0/24"
    clients = ["203.0.113.10"] * top
    clients += [f"198.51.100.{i}" for i in range(1, 1001 - top)]
    for client in clients:
        _resolve_through_listed_proxy(client)
    records = _end_window(summary_clock, _request("10.0.0.1", "192.0.2.1"))
    assert records == [
        {
            "event": expected[0],
            "log_level": expected[1],
            "calls": 1000,
            "distinct": 1001 - top,
            "distinct_at_cap": False,
            "top_share": round(top / 1000, 2),
            "proxy_share": 0.0,
        }
    ]


POOLS = {
    "private": "10.8.1.{:d}",
    "public": "35.191.9.{:d}",
    "unique_local": "fd00::8:{:x}",
    "shared": "100.64.0.{:d}",
}


@pytest.mark.parametrize("pool", sorted(POOLS))
@pytest.mark.parametrize(
    "pooled,calls,expected",
    [(800, 1000, WARNING), (790, 1000, INFO), (800, 999, INFO)],
)
def test_resolution_onto_a_pool_of_proxies_logs_a_warning(
    settings, summary_clock, pool, pooled, calls, expected
):
    # Ten unlisted proxies connect directly and send X-Forwarded-For, so each
    # of their requests resolves to the proxy itself, whatever its range.
    settings.AUTH_TRUSTED_PROXY_CIDRS = "10.0.0.0/24"
    for i in range(pooled):
        proxy = POOLS[pool].format(i % 10 + 1)
        request = _request(proxy, "198.51.100.7, 203.0.113.10")
        assert client_ip.get_client_ip(request)[0] == proxy
    for i in range(1, calls + 1 - pooled):
        _resolve_through_listed_proxy(f"198.51.100.{i}")
    records = _end_window(summary_clock, _request("10.0.0.1", "192.0.2.1"))
    assert records == [
        {
            "event": expected[0],
            "log_level": expected[1],
            "calls": calls,
            "distinct": 10 + calls - pooled,
            "distinct_at_cap": False,
            "top_share": round(pooled // 10 / calls, 2),
            "proxy_share": round(pooled / calls, 2),
        }
    ]


def test_private_clients_behind_a_listed_proxy_log_an_info_summary(
    settings, summary_clock
):
    # Intranet clients with private addresses are not counted as proxies.
    settings.AUTH_TRUSTED_PROXY_CIDRS = "10.0.0.0/24"
    for i in range(1000):
        client = f"192.168.{i // 250}.{i % 250 + 1}"
        assert _resolve_through_listed_proxy(client) == client
    records = _end_window(summary_clock, _request("10.0.0.1", "192.0.2.1"))
    assert records == [
        {
            "event": "client_ip_resolution_summary",
            "log_level": "info",
            "calls": 1000,
            "distinct": 1000,
            "distinct_at_cap": False,
            "top_share": 0.0,
            "proxy_share": 0.0,
        }
    ]


@pytest.mark.parametrize("forwarded", ["", " "])
def test_requests_without_a_forwarded_header_are_not_counted(
    settings, summary_clock, forwarded
):
    settings.AUTH_TRUSTED_PROXY_CIDRS = "10.0.0.0/24"
    for _ in range(1000):
        client_ip.get_client_ip(_request("10.0.0.1", forwarded))
    records = _end_window(summary_clock, _request("10.0.0.1", "192.0.2.1"))
    assert records == []
    # The first counted call opens the window.
    assert client_ip._window["calls"] == 1


def test_unset_setting_records_nothing(unset, summary_clock):
    for _ in range(1000):
        client_ip.get_client_ip(_request("10.0.0.1", "203.0.113.10"))
    records = _end_window(summary_clock, _request("10.0.0.1", "192.0.2.1"))
    assert records == []
    assert client_ip._window == client_ip._new_window()


def test_summary_carries_no_request_bound_fields(settings, monkeypatch, summary_clock):
    settings.AUTH_TRUSTED_PROXY_CIDRS = "10.0.0.0/24"
    previous = structlog.get_config()
    cap = LogCapture()
    structlog.configure(
        processors=[merge_contextvars, cap], cache_logger_on_first_use=False
    )
    monkeypatch.setattr(client_ip, "logger", structlog.get_logger("tfc.client_ip"))
    try:
        bind_contextvars(
            ip="192.0.2.50",
            client_ip="192.0.2.50",
            user_email="user@example.com",
            http_path="/accounts/signup/",
        )
        # A log in the request context does carry the bound fields.
        client_ip.logger.info("bound_control")
        request = _request("10.0.0.1", "198.51.100.7, 10.0.0.2")
        client_ip.get_client_ip(request)
        summary_clock.now += client_ip._SUMMARY_WINDOW
        client_ip.get_client_ip(request)
    finally:
        clear_contextvars()
        structlog.configure(**previous)
    control = [e for e in cap.entries if e["event"] == "bound_control"]
    assert control[0]["user_email"] == "user@example.com"
    summaries = _summaries(cap.entries)
    assert len(summaries) == 1
    assert _level(summaries[0]) == INFO
    assert set(summaries[0]) == SUMMARY_FIELDS | {"event", "log_level"}


def test_distinct_addresses_stop_at_the_cap(settings, monkeypatch, summary_clock):
    monkeypatch.setattr(client_ip, "_SUMMARY_MAX_DISTINCT", 5)
    settings.AUTH_TRUSTED_PROXY_CIDRS = "10.0.0.0/24"
    for i in range(8):
        client_ip.get_client_ip(_request("10.0.0.1", f"198.51.100.{i + 1}"))
    # An address already held is still counted at the cap.
    client_ip.get_client_ip(_request("10.0.0.1", "198.51.100.1"))
    assert len(client_ip._window["counts"]) == 5
    assert client_ip._window["at_cap"] is True
    records = _end_window(summary_clock, _request("10.0.0.1", "192.0.2.1"))
    assert records == [
        {
            "event": "client_ip_resolution_summary",
            "log_level": "info",
            "calls": 9,
            "distinct": 5,
            "distinct_at_cap": True,
            "top_share": 0.22,
            "proxy_share": 0.0,
        }
    ]


# --- unset: resolution as before -------------------------------------------


@pytest.fixture
def unset(settings, monkeypatch):
    settings.AUTH_TRUSTED_PROXY_CIDRS = ""
    monkeypatch.delenv("AUTH_TRUSTED_PROXY_CIDRS", raising=False)


@pytest.mark.parametrize("value", [",", " , ", "0"])
def test_supplied_value_without_a_usable_entry_trusts_no_proxy(settings, value):
    settings.AUTH_TRUSTED_PROXY_CIDRS = value
    assert client_ip.trusted_proxies_configured()
    request = _request("10.0.0.1", "198.51.100.10, 10.0.0.2")
    assert client_ip.get_client_ip(request) == ("10.0.0.1", False)


@pytest.mark.parametrize(
    "first,second",
    [
        ("198.51.100.10:50123", "198.51.100.11:50124"),
        ("[2001:db8::10]:50123", "[2001:db8::11]:50124"),
        ("[2001:db8::10]", "[2001:db8::11]"),
    ],
)
def test_clients_with_ports_behind_one_listed_proxy_get_distinct_keys(
    settings, first, second
):
    settings.AUTH_TRUSTED_PROXY_CIDRS = "10.0.0.0/24"
    keys = {
        client_ip.get_client_ip(_request("10.0.0.5", f"{client}, 10.0.0.9:443"))[0]
        for client in (first, second)
    }
    assert len(keys) == 2
    assert all(":" not in key or "::" in key for key in keys)
    assert "10.0.0.5" not in keys


@pytest.mark.parametrize(
    "client,expected",
    [
        ("198.51.100.10:50123", "198.51.100.10"),
        ("[2001:db8::10]:443", "2001:db8::10"),
        ("[::ffff:198.51.100.10]:443", "198.51.100.10"),
    ],
)
def test_port_is_dropped_from_the_client_address(settings, client, expected):
    settings.AUTH_TRUSTED_PROXY_CIDRS = "10.0.0.0/24"
    assert client_ip.get_client_ip(_request("10.0.0.5", client))[0] == expected


@pytest.mark.parametrize(
    "malformed",
    [
        "198.51.100.10:",
        "198.51.100.10:0",
        "198.51.100.10:65536",
        "198.51.100.10:http",
        "[2001:db8::10",
        "[2001:db8::10]x",
        "[2001:db8::10]:",
        "[198.51.100.10]",
        "[198.51.100.10]:443",
    ],
)
def test_malformed_port_forms_keep_the_connection_address(settings, malformed):
    settings.AUTH_TRUSTED_PROXY_CIDRS = "10.0.0.0/24"
    assert client_ip.get_client_ip(_request("10.0.0.5", malformed))[0] == "10.0.0.5"


@pytest.mark.parametrize("value", ["", "  ", [], (), None])
def test_empty_values_count_as_unset(settings, monkeypatch, value):
    monkeypatch.delenv("AUTH_TRUSTED_PROXY_CIDRS", raising=False)
    settings.AUTH_TRUSTED_PROXY_CIDRS = value
    assert not client_ip.trusted_proxies_configured()
    request = _request("10.0.0.1", "198.51.100.10, 10.0.0.2")
    assert client_ip.get_client_ip(request) == ("198.51.100.10", True)


@pytest.mark.parametrize(
    "caller,forwarded,real_ip,expected",
    [
        ("authentication", "not-an-ip, 1.2.3.4, 10.0.0.2", None, "1.2.3.4"),
        ("authentication", "", None, "203.0.113.7"),
        ("monitoring", "1.2.3.4, 10.0.0.2", None, "1.2.3.4"),
        ("monitoring", "", None, "203.0.113.7"),
        ("general_methods", "1.2.3.4, 10.0.0.2", None, "1.2.3.4"),
        ("telemetry", " 1.2.3.4 , 10.0.0.2", None, "1.2.3.4"),
        ("telemetry", "", "9.9.9.9", "9.9.9.9"),
        # These two key on the connection unless proxies are configured.
        ("mcp", "1.2.3.4", None, "203.0.113.7"),
        ("webhook", "1.2.3.4", None, "203.0.113.7"),
        # DRF's own identity: the whole header without spaces.
        ("totp", "1.2.3.4, 10.0.0.2", None, "1.2.3.4,10.0.0.2"),
    ],
)
def test_unset_callers_resolve_as_before(unset, caller, forwarded, real_ip, expected):
    request = _request("203.0.113.7", forwarded, real_ip=real_ip)
    assert CALLERS[caller](request) == expected


def test_unset_activation_limit_keys_on_the_first_forwarded_entry(unset):
    from accounts.views.signup import activate_account

    request = APIRequestFactory().get(
        "/accounts/activate/x/y/",
        REMOTE_ADDR="10.0.0.1",
        HTTP_X_FORWARDED_FOR=" 198.51.100.7 , 10.0.0.2",
    )
    with patch("accounts.views.signup.is_oss", return_value=False):
        activate_account(request, "x", "y")
    assert cache.get("activate_account_rate:198.51.100.7") == 1
