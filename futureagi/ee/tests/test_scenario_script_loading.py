"""Script scenarios: the graph generators load the script through the guarded
fetch and store one generic state whenever it cannot be loaded.

The real ``safe_fetch`` guard runs; only DNS and the HTTP pool's request are
stubbed. All hosts, addresses and records are synthetic.
"""

import io
import ipaddress
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import urllib3

from ee.agenthub.scenario_graph import graph_generator, old_graph_generator
from simulate.utils.script_url import SCRIPT_MAX_BYTES

PUBLIC_IP = "93.184.216.34"
SCRIPT_TEXT = "Agent: Hello, how can I help?\nUser: I want to book a visit."
GENERIC_UNAVAILABLE = {"has_script": False, "status": "unavailable"}
STORED_KEYS = {
    "nodes",
    "edges",
    "generated_at",
    "agent_definition_id",
    "agent_name",
    "script_url",
    "script_info",
}
# Text that would show why a fetch failed; none of it may reach graph_data.
DETAIL_MARKERS = (
    "10.0.0.5",
    "169.254",
    "private",
    "internal",
    "resolve",
    "timed out",
    "deadline",
    "byte limit",
    "404",
    "Not found",
    "error",
    "redirect",
)


@pytest.fixture
def script_network(monkeypatch):
    network = SimpleNamespace(
        requests=[],
        addresses={},
        error=None,
        routes={
            "/script.txt": (
                200,
                {"Content-Type": "text/plain; charset=utf-8"},
                SCRIPT_TEXT.encode(),
            ),
            "/missing.txt": (404, {"Content-Type": "text/plain"}, b"Not found"),
            "/big.txt": (
                200,
                {"Content-Type": "text/plain"},
                b"a" * (SCRIPT_MAX_BYTES + 1),
            ),
            "/start": (
                302,
                {"Location": "http://169.254.169.254/latest/meta-data/"},
                b"",
            ),
        },
    )

    def resolve(host, port, *args, **kwargs):
        try:
            default_ip = str(ipaddress.ip_address(host))
        except ValueError:
            default_ip = PUBLIC_IP
        return [
            (None, None, None, None, (ip, 0))
            for ip in network.addresses.get(host, [default_ip])
        ]

    def pool_request(pool, method, path, *, headers, redirect, preload_content):
        assert redirect is False
        network.requests.append(path)
        if network.error is not None:
            raise network.error
        status, response_headers, body = network.routes[path]
        return urllib3.HTTPResponse(
            status=status,
            headers=response_headers,
            body=io.BytesIO(body),
            preload_content=False,
        )

    monkeypatch.setattr("tfc.utils.ssrf_guard.socket.getaddrinfo", resolve)
    monkeypatch.setattr(urllib3.HTTPConnectionPool, "request", pool_request)
    return network


@pytest.fixture
def saved_graphs(monkeypatch):
    """Stand-ins for the database and the LLM agent; keeps what would be saved."""
    saved = []

    def create(**kwargs):
        saved.append(kwargs)
        return SimpleNamespace(id="graph-1", **kwargs)

    for module in (graph_generator, old_graph_generator):
        fake_graph_model = MagicMock()
        fake_graph_model.objects.create.side_effect = create
        monkeypatch.setattr(module, "ScenarioGraph", fake_graph_model)
        monkeypatch.setattr(module, "SyntheticDataAgent", MagicMock())
    return saved


def _agent_definition():
    return SimpleNamespace(
        id="agent-1",
        agent_name="Synthetic Clinic Agent",
        agent_type="voice",
        organization=None,
    )


def _scenario():
    return SimpleNamespace(id="scenario-1", metadata=None)


def _generate_and_save(script_url):
    generator = graph_generator.ConversationGraphGenerator(
        agent_definition=_agent_definition(),
        scenario=_scenario(),
        script_url=script_url,
    )
    generator._save_graph_to_database({"nodes": [], "edges": []})
    return generator


def _old_generate_and_save(monkeypatch, script_url):
    fake_agents = MagicMock()
    fake_agents.no_workspace_objects.get.return_value = _agent_definition()
    monkeypatch.setattr(old_graph_generator, "AgentDefinition", fake_agents)
    generator = old_graph_generator.ConversationGraphGenerator(
        agent_definition_id="agent-1",
        scenario=_scenario(),
        script_url=script_url,
    )
    generator._save_graph_to_database({"nodes": [], "edges": []})
    return generator


def _stored_graph_data(saved_graphs):
    [kwargs] = saved_graphs
    return kwargs["graph_config"]["graph_data"]


def _assert_no_detail(graph_data, script_url):
    assert set(graph_data) == STORED_KEYS
    assert graph_data["script_url"] == script_url
    # The URL is the caller's own input; the timestamp's digits could match.
    skipped = {"script_url", "generated_at"}
    rest = {key: value for key, value in graph_data.items() if key not in skipped}
    stored = json.dumps(rest)
    for marker in DETAIL_MARKERS:
        assert marker not in stored, marker


FAILURES = {
    "private_literal": ("http://10.0.0.5/script.txt", None),
    "private_dns": ("https://inner.example.com/script.txt", "private_dns"),
    "redirect_to_private": ("https://scripts.example.com/start", None),
    "oversize": ("https://scripts.example.com/big.txt", None),
    "timeout": ("https://scripts.example.com/script.txt", "timeout"),
    "not_found": ("https://scripts.example.com/missing.txt", None),
}


def _arrange(network, setup):
    network.addresses["inner.example.com"] = ["10.0.0.5"]
    if setup == "timeout":
        network.error = TimeoutError("URL fetch deadline exceeded.")


def test_public_https_script_is_loaded_and_recorded(script_network, saved_graphs):
    url = "https://scripts.example.com/script.txt"

    generator = _generate_and_save(url)

    assert generator.script_content == SCRIPT_TEXT
    assert script_network.requests == ["/script.txt"]
    graph_data = _stored_graph_data(saved_graphs)
    assert graph_data["script_info"] == {"has_script": True, "status": "loaded"}


@pytest.mark.parametrize("case", sorted(FAILURES))
def test_every_failure_stores_the_same_generic_state(
    script_network, saved_graphs, case
):
    url, setup = FAILURES[case]
    _arrange(script_network, setup)

    generator = _generate_and_save(url)

    assert generator.script_content is None
    graph_data = _stored_graph_data(saved_graphs)
    assert graph_data["script_info"] == GENERIC_UNAVAILABLE
    _assert_no_detail(graph_data, url)


def test_private_address_is_never_requested(script_network, saved_graphs):
    _arrange(script_network, None)

    _generate_and_save("http://10.0.0.5/script.txt")
    _generate_and_save("https://inner.example.com/script.txt")

    assert script_network.requests == []


def test_redirect_to_private_address_stops_after_first_hop(
    script_network, saved_graphs
):
    _generate_and_save("https://scripts.example.com/start")

    assert script_network.requests == ["/start"]


@pytest.mark.parametrize("case", sorted(FAILURES))
def test_old_generator_stores_the_same_generic_state(
    script_network, saved_graphs, monkeypatch, case
):
    url, setup = FAILURES[case]
    _arrange(script_network, setup)

    generator = _old_generate_and_save(monkeypatch, url)

    assert generator.script_content is None
    graph_data = _stored_graph_data(saved_graphs)
    assert graph_data["script_info"] == GENERIC_UNAVAILABLE
    _assert_no_detail(graph_data, url)


def test_old_generator_loads_public_script(script_network, saved_graphs, monkeypatch):
    generator = _old_generate_and_save(
        monkeypatch, "https://scripts.example.com/script.txt"
    )

    assert generator.script_content == SCRIPT_TEXT
    graph_data = _stored_graph_data(saved_graphs)
    assert graph_data["script_info"] == {"has_script": True, "status": "loaded"}


@pytest.mark.parametrize("module", [graph_generator, old_graph_generator])
def test_script_is_fetched_for_the_scenarios_organization(
    saved_graphs, monkeypatch, module
):
    """An upload is loaded only as the scenario's organization's own, so the
    fetch is told which organization that is."""
    org_id = "00000000-0000-4000-8000-00000000000a"
    url = "http://localhost:9005/synthetic-uploads/tempcust/org/a.txt"
    calls = []
    monkeypatch.setattr(
        module, "fetch_script", lambda *args: calls.append(args) or SCRIPT_TEXT
    )
    fake_agents = MagicMock()
    fake_agents.no_workspace_objects.get.return_value = _agent_definition()
    monkeypatch.setattr(module, "AgentDefinition", fake_agents)
    scenario = SimpleNamespace(id="scenario-1", metadata=None, organization_id=org_id)

    generator = module.ConversationGraphGenerator(
        agent_definition_id="agent-1", scenario=scenario, script_url=url
    )

    assert generator.script_content == SCRIPT_TEXT
    assert calls == [(url, org_id)]


def test_without_script_url_nothing_is_fetched(script_network, saved_graphs):
    _generate_and_save(None)

    assert script_network.requests == []
    graph_data = _stored_graph_data(saved_graphs)
    assert graph_data["script_info"] == {"has_script": False}
    assert "script_url" not in graph_data
