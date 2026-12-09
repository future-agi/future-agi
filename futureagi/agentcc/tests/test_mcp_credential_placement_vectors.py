"""IR-CN7-2 (AM-C20 item 2) and AM-C22 (the CW2 preamble): Django's
push-time placement rule is the gateway's. mcp_credential_placement's
check_secret answers every vector in the gateway's shared file
(credtemplate/testdata/placement-vectors.json, which the gateway's
TestPlacementVectors reads too) as credtemplate.Check does, and
check_catalog_secret, with the file's catalog read by
connector_catalog_parts.from_providers, every vector with a catalog_ref as
credtemplate.ForCatalogSecret does: the same refusals, naming the same
field, and no reason that holds the value. If either side drifts, its own
test fails.

pushed_placement_problem is what the push applies: check_catalog_secret for
an org server's secret that states a placement (in, name or parts) or whose
server has a catalog_ref, as the gateway's admin PUT does
(credtemplate.Applies); the unchanged header path for any other; the
header-only rule for a managed tool credential."""

import json
import re
from pathlib import Path

import pytest
from structlog.testing import capture_logs

from agentcc.services import connector_catalog_parts as catalog_parts
from agentcc.services import mcp_credential_placement as placement
from agentcc.services.connector_catalog_parts import Declared

VECTORS = (
    Path(__file__).resolve().parents[3]
    / "agentcc-gateway/internal/mcp/credtemplate/testdata/placement-vectors.json"
)
DJANGO_COPY = Path(__file__).resolve().parents[1] / "connector_catalog" / "catalog.json"
SCHEMA = (
    Path(__file__).resolve().parents[3]
    / "agentcc-gateway/catalog/connectors/schema/connector-manifest.v1.json"
)


def _doc():
    return json.loads(VECTORS.read_text())


def _vectors():
    return _doc()["vectors"]


FIXTURE_CATALOG = catalog_parts.from_providers(_doc()["catalog"]["providers"])


@pytest.mark.parametrize("vector", _vectors(), ids=lambda v: v["name"])
def test_check_secret_agrees_with_the_gateway(vector):
    if vector.get("catalog_ref"):
        got = placement.check_catalog_secret(
            vector["url"],
            vector["secret"],
            vector.get("reference_header", ""),
            vector["catalog_ref"],
            None if vector.get("no_catalog") else FIXTURE_CATALOG,
            part_values=vector.get("part_values"),
        )
    else:
        got = placement.check_secret(
            vector["url"], vector["secret"], vector.get("reference_header", "")
        )
    if vector["ok"]:
        assert got is None, f"refused {got and got[0]}"
        return
    assert got is not None and got[0] == vector["field"], got
    value = vector["secret"].get("value") or ""
    if len(value) > 2:
        assert value not in got[1]
    # A reason names the part, never a customer-set value.
    for given in (vector.get("part_values") or {}).values():
        if len(given) > 2:
            assert given not in got[1], vector["name"]


def test_the_vectors_cover_every_placement():
    seen = {v["secret"].get("in") or "" for v in _vectors()}
    assert {"", "header", "query", "url_variable"} <= seen
    assert any(v["secret"].get("parts") and v["ok"] for v in _vectors())
    # The catalog rules (AM-C22): every provider of the fixture is placed by
    # some vector, and each refusal the catalog decides is among them.
    by_catalog = [v for v in _vectors() if v.get("catalog_ref")]
    assert len(FIXTURE_CATALOG) == len(_doc()["catalog"]["providers"]) >= 10
    used = {v["catalog_ref"].split("@")[0] for v in by_catalog}
    providers = _doc()["catalog"]["providers"]
    assert {f"{p['app']}/{p['id']}" for p in providers} <= used
    # AM-C23 (a): with no catalog loaded the pushed parts are still checked
    # first, then the catalog_ref is refused.
    no_catalog = [v for v in by_catalog if v.get("no_catalog")]
    assert len(no_catalog) >= 3 and not any(v["ok"] for v in no_catalog)
    assert {v["field"] for v in no_catalog} >= {"catalog_ref", "type"}
    fields = {v.get("field") for v in by_catalog if not v["ok"]}
    assert {"catalog_ref", "parts", "parts[0].name", "header", "name", "url"} <= fields
    # Customer-set key parts (gwc2197): each is filled from part_values.
    assert "part_values" in fields
    customer = [v for v in by_catalog if v.get("part_values") is not None]
    assert sum(v["ok"] for v in customer) >= 4
    assert {
        f"{p['app']}/{p['id']}"
        for p in providers
        if any(
            part.get("source") == "customer" for part in p["auth"]["credentialParts"]
        )
    } == {
        "acme/customer-id",
        "acme/customer-ids",
        "acme/customer-query",
        "acme/host-cloud",
        "acme/host-two",
        "acme/host-and-id",
    }
    # Host selectors: each provider that declares one is placed by an accepted
    # and a refused vector, and the refusal rules each have a vector.
    selectors = {
        f"{p['app']}/{p['id']}"
        for p in providers
        if any(
            part.get("kind") == "host_selector" for part in p["auth"]["credentialParts"]
        )
    }
    assert selectors == {"acme/host-cloud", "acme/host-two", "acme/host-and-id"}
    for ref in selectors:
        mine = [v for v in by_catalog if v["catalog_ref"].split("@")[0] == ref]
        assert any(v["ok"] for v in mine) and any(not v["ok"] for v in mine), ref
    assert sum(1 for v in by_catalog if "host selector" in v["name"]) >= 30
    assert sum(v["ok"] for v in by_catalog) >= 10


URL = "https://mcp.example.com/mcp"


@pytest.mark.parametrize(
    "secret, url, catalog_ref, field",
    [
        # A secret pushed as before keeps the gateway's header path,
        # unchecked, so nothing that pushed before CN7 is refused now ...
        ({"type": "api_key", "header": "Host", "value": "v-1"}, URL, None, None),
        (
            {"type": "api_key", "header": "x-k", "value": " v-1"},
            URL + "/{x}",
            None,
            None,
        ),
        # ... unless its server was added from the catalog (the gateway
        # compiles a template for it).
        (
            {"type": "api_key", "header": "Host", "value": "v-1"},
            URL,
            "a/b@1.0.0",
            "header",
        ),
        # A stated placement is checked by the gateway's rule.
        (
            {"type": "api_key", "in": "query", "name": "k", "value": "v-1"},
            URL,
            None,
            None,
        ),
        (
            {"type": "bearer", "in": "query", "name": "k", "value": "v-1"},
            URL,
            None,
            "type",
        ),
        (
            {"type": "api_key", "in": "url_variable", "name": "t", "value": "v-1"},
            URL,
            None,
            "name",
        ),
        (
            {"type": "api_key", "in": "url_variable", "name": "t", "value": "v-1"},
            URL + "/{t}",
            None,
            None,
        ),
        (
            {
                "type": "api_key",
                "in": "header",
                "name": "A",
                "value": "v-1",
                "parts": [{"in": "header", "name": "B", "value": "v-2"}],
            },
            URL,
            None,
            None,
        ),
        (
            {"type": "api_key", "in": "cookie", "name": "s", "value": "v-1"},
            URL,
            None,
            "in",
        ),
        # A managed tool credential still goes in a header only.
        (
            {"type": "api_key", "in": "query", "name": "k", "value": "v-1"},
            None,
            None,
            "in",
        ),
        (
            {
                "type": "api_key",
                "header": "A",
                "value": "v-1",
                "parts": [{"in": "header", "name": "B", "value": "v-2"}],
            },
            None,
            None,
            "parts",
        ),
        ({"type": "api_key", "header": "x-k", "value": "v-1"}, None, None, None),
    ],
    ids=[
        "legacy-header-unchecked",
        "legacy-value-and-url-unchecked",
        "legacy-header-with-catalog-ref",
        "query",
        "bearer-in-query",
        "url-variable-not-in-url",
        "url-variable",
        "parts",
        "unknown-in",
        "managed-query",
        "managed-parts",
        "managed-header",
    ],
)
def test_pushed_placement_problem(secret, url, catalog_ref, field):
    got = placement.pushed_placement_problem(secret, url, None, catalog_ref)
    assert (got[0] if got else None) == field
    if got:
        assert "v-1" not in got[1] and "v-2" not in got[1]


def test_pushed_placement_problem_places_a_catalog_ref_by_the_catalog():
    """A secret pushed as before is checked once its server has a
    catalog_ref (credtemplate.Applies), by the parts the provider declares:
    the close key pushes, a bearer token for close does not, and with no
    catalog the catalog_ref itself is refused."""
    url = "https://mcp.example.com/mcp"
    key = {"type": "api_key", "header": "Close-API-Key", "value": "v-1"}
    bearer = {"type": "bearer", "header": "Authorization", "value": "v-1"}
    ref = "close/api-key@1.3.0"
    assert (
        placement.pushed_placement_problem(key, url, None, ref, FIXTURE_CATALOG) is None
    )
    got = placement.pushed_placement_problem(bearer, url, None, ref, FIXTURE_CATALOG)
    assert got[0] == "parts" and "v-1" not in got[1]
    assert (
        placement.pushed_placement_problem(bearer, url, None, None, FIXTURE_CATALOG)
        is None
    )
    assert placement.pushed_placement_problem(key, url, None, ref)[0] == "catalog_ref"
    # The reference header places a key pushed with no header of its own.
    bare = {"type": "api_key", "value": "v-1"}
    assert (
        placement.pushed_placement_problem(
            bare, url, "Close-API-Key", ref, FIXTURE_CATALOG
        )
        is None
    )


def test_reserved_headers_are_the_gateways():
    """The names the gateway's credtemplate.ReservedHeader refuses (beyond
    Django's pre-CW1 list): the vault, the push and the gateway refuse the
    same headers (TestReservedHeadersCoverEveryList checks this list against
    the gateway's from its side)."""
    for name in (
        "Accept-Encoding",
        "Proxy-Authorization",
        "TE",
        "Traceparent",
        "Upgrade",
        "Mcp-Anything",
        "X-Agentcc-Org",
        "X-Omega-Run",
        "Mcp-Session-Id",
        "Host",
    ):
        assert placement.reserved_header(name), name
    for name in ("Authorization", "X-Api-Key", "Close-API-Key", "DD-API-KEY"):
        assert not placement.reserved_header(name), name


def test_the_prefix_rule_is_the_manifests():
    """A header part's prefix follows connector-manifest/v1 credentialPrefix,
    as the gateway's credtemplate does (TestPatternsMatchTheContracts): one
    space inside is admitted, so PagerDuty's "Token token=" is, and quotes,
    control characters and any other space are refused."""
    defs = json.loads(SCHEMA.read_text())["$defs"]
    manifest = re.compile(defs["credentialPrefix"]["pattern"])
    samples = [chr(c) for c in range(256)] + ["a" + chr(c) for c in range(256)]
    samples += ["Bearer ", "Bearer  ", "Token", " x", "Token token=", "Token token= "]
    samples += ["Token  token=", "a b c", '"Bearer" ', "a'b", "Token token=\n"]
    for sample in samples:
        ours = placement.PREFIX.fullmatch(sample) is not None
        assert ours == (manifest.fullmatch(sample) is not None), repr(sample)
    for prefix in ("Bearer ", "Token token="):
        assert placement._check_part("header", "Authorization", "v-1", prefix) is None
    for prefix in ("Bearer  ", "Token  token=", '"Bearer" ', "Token\ttoken="):
        got = placement._check_part("header", "Authorization", "v-1", prefix)
        assert got[0] == "prefix", repr(prefix)


# --- The catalog the push places a catalog_ref server's key by (AM-C22) -------


def test_the_django_copy_is_read_as_the_gateway_reads_its_catalog():
    """CN6's Django copy (equal to the bundle the gateway embeds, by
    agentcc-catalog check) gives close/api-key's declared parts, in order:
    the key, and Close-Scope with its constant value, which the gateway adds
    (TestEmbeddedCloseKeyReachesTheUpstreamWithItsScope)."""
    parts = catalog_parts.load(DJANGO_COPY)
    assert parts is not None
    version, declared = parts.credential_parts("close", "api-key")
    assert version == "1.0.0"
    assert declared == (
        Declared("header", "Close-API-Key", True),
        Declared("header", "Close-Scope", False, "mcp.read"),
    )
    assert parts.credential_parts("linear", "api-key")[1] == (
        Declared("header", "Authorization", True, prefix="Bearer "),
    )
    # The version the record declares: CN24pre-b (6557b51930) bumped
    # apps/github/providers/remote.yaml 1.0.0 -> 1.0.1 when it added its
    # x-omega.publicClient fact; IR-CN24pb-1 (3ee351fe88) rebuilt this copy.
    # Its sign-in help (auth.help) then bumped it 1.0.1 -> 1.0.2, and a later
    # catalog change 1.0.2 -> 1.0.3.
    assert parts.credential_parts("github", "remote") == ("1.0.3", ())
    assert parts.credential_parts("close", "nope") is None
    raw = json.loads(DJANGO_COPY.read_text())
    assert len(parts) == len(raw["providers"])


def test_the_pagerduty_key_is_pushed_alone_and_placed_after_its_prefix():
    """pagerduty/api-key declares its key in Authorization after
    "Token token=". The push carries the key alone, typed api_key, and the
    gateway places the record's prefix before it, so the push takes it
    (authorization_prefix names the prefix the gateway places), as the
    gateway's TestEmbeddedPagerDutyKeyIsSentAfterItsPrefix does. A pushed
    secret that names a prefix is read without it: the record's prefix is
    the one placed. A bearer push is refused, naming the secret's field and
    both prefixes, never the key."""
    parts = catalog_parts.load(DJANGO_COPY)
    assert parts.credential_parts("pagerduty", "api-key") == (
        "1.0.0",
        (Declared("header", "Authorization", True, prefix="Token token="),),
    )
    url = "https://mcp.pagerduty.com/mcp"
    ref = "pagerduty/api-key@1.0.0"
    key = "pd-test-value-7c41"
    for secret in (
        {"type": "api_key", "header": "Authorization", "value": key},
        {"type": "api_key", "in": "header", "name": "Authorization", "value": key},
        {
            "type": "api_key",
            "header": "Authorization",
            "value": key,
            "prefix": "Basic ",
        },
    ):
        assert placement.pushed_placement_problem(secret, url, None, ref, parts) is None
        assert placement.authorization_prefix(secret, ref, parts) == "Token token="
    for secret, field in (
        ({"type": "bearer", "header": "Authorization", "value": key}, "header"),
        (
            {"type": "bearer", "in": "header", "name": "Authorization", "value": key},
            "name",
        ),
    ):
        got = placement.pushed_placement_problem(secret, url, None, ref, parts)
        assert got is not None and got[0] == field, got
        assert "'Bearer '" in got[1] and "'Token token='" in got[1]
        assert key not in got[1]
        assert placement.authorization_prefix(secret, ref, parts) == ""


def test_only_a_declared_non_bearer_prefix_is_put_before_a_key():
    """authorization_prefix is the record's prefix for a catalog server's
    api_key in Authorization, and "" for every other secret: a provider that
    declares "Bearer " or no prefix, a key in another header or the query, a
    bearer, a server with no catalog_ref, and no catalog."""
    key = {"type": "api_key", "header": "Authorization", "value": "v-1"}
    assert placement.authorization_prefix(key, "acme/token@2.0.0", FIXTURE_CATALOG) == (
        "Token "
    )
    for secret, ref, catalog in (
        (key, "linear/api-key@1.0.0", FIXTURE_CATALOG),
        (key, "acme/bare-authorization@1.0.0", FIXTURE_CATALOG),
        (key, "acme/token@1.0.0", None),
        (key, "", FIXTURE_CATALOG),
        (key, None, FIXTURE_CATALOG),
        (key, "acme/missing@1.0.0", FIXTURE_CATALOG),
        (key, "acme/token@3.0.0", FIXTURE_CATALOG),
        (key, "not a ref", FIXTURE_CATALOG),
        (
            {"type": "api_key", "header": "X-Api-Key", "value": "v-1"},
            "acme/region@1.0.0",
            FIXTURE_CATALOG,
        ),
        (
            {"type": "api_key", "in": "query", "name": "api_key", "value": "v-1"},
            "acme/query-key@1.0.0",
            FIXTURE_CATALOG,
        ),
        ({"type": "bearer", "value": "v-1"}, "acme/token@2.0.0", FIXTURE_CATALOG),
        ("not a secret", "acme/token@2.0.0", FIXTURE_CATALOG),
    ):
        assert placement.authorization_prefix(secret, ref, catalog) == "", (secret, ref)


def test_a_prefixed_value_never_holds_a_control_character():
    """prefixed_value is the header value sent for a key after its declared
    prefix: the prefix as credentialPrefix allows it and the key as the vault
    stores it, so CR, LF, NUL, a tab or DEL never reaches the header. A
    refusal names neither."""
    assert placement.prefixed_value("Token token=", "k-1") == "Token token=k-1"
    for prefix, value in (
        ("Token token=\r\n", "key-1"),
        ("Token token=", "key-1\nX-Injected: 1"),
        ("Token\ttoken=", "key-1"),
        ("Token token=", "key-1\x00"),
        ("Token token=", "key-1\x7f"),
        ("Token token=", " key-1"),
        ('"Token" ', "key-1"),
        ("", "key-1"),
    ):
        with pytest.raises(ValueError) as refused:
            placement.prefixed_value(prefix, value)
        assert "key-1" not in str(refused.value)


def test_no_catalog_refuses_every_catalog_ref(tmp_path):
    """A copy that cannot be read is no catalog: every catalog_ref is
    refused, as a gateway with no catalog refuses it, never pushed; a server
    with no catalog_ref is unchanged."""
    secret = {"type": "api_key", "header": "Close-API-Key", "value": "v-1"}
    url = "https://mcp.example.com/mcp"
    with capture_logs() as logs:
        missing = catalog_parts.load(tmp_path / "missing.json")
    assert missing is None
    assert logs[0]["event"] == "connector_catalog_parts_unavailable"
    (tmp_path / "not-a-bundle.json").write_text('{"schema": "other"}')
    assert catalog_parts.load(tmp_path / "not-a-bundle.json") is None
    (tmp_path / "not-json.json").write_text("{")
    assert catalog_parts.load(tmp_path / "not-json.json") is None
    got = placement.pushed_placement_problem(
        secret, url, None, "close/api-key@1.0.0", None
    )
    assert got[0] == "catalog_ref" and "v-1" not in got[1]
    assert placement.pushed_placement_problem(secret, url, None, None, None) is None


def test_a_provider_record_that_cannot_be_read_is_left_out():
    """An unreadable or repeated provider is one the catalog does not have,
    so its catalog_ref is refused; the rest of the catalog stands."""
    good = {
        "app": "close",
        "id": "api-key",
        "version": "1.0.0",
        "auth": {"credentialParts": [{"in": "header", "name": "K", "secret": True}]},
    }
    unreadable = [
        {**good, "id": "no-auth", "auth": None},
        {**good, "id": "bad-parts", "auth": {"credentialParts": {}}},
        {
            **good,
            "id": "bad-secret",
            "auth": {"credentialParts": [{"in": "header", "name": "K"}]},
        },
        {
            **good,
            "id": "bad-value",
            "auth": {
                "credentialParts": [
                    {"in": "header", "name": "K", "secret": False, "value": 1}
                ]
            },
        },
        {**good, "id": "no-version", "version": None},
        "not-a-record",
    ]
    repeated = {**good, "app": "twice"}
    with capture_logs() as logs:
        parts = catalog_parts.from_providers([good, *unreadable, repeated, repeated])
    assert len(parts) == 1
    assert parts.credential_parts("close", "api-key")[0] == "1.0.0"
    for record in unreadable[:-1]:
        assert parts.credential_parts(record["app"], record["id"]) is None
    assert parts.credential_parts("twice", "api-key") is None
    events = [entry["event"] for entry in logs]
    assert events.count("connector_catalog_parts_record_unreadable") == 6
    assert events.count("connector_catalog_parts_provider_repeated") == 1
    assert catalog_parts.parse({"schema": catalog_parts.BUNDLE_SCHEMA}) is None


# --- Customer-set key parts (gwc2197) ------------------------------------------


def test_a_customer_part_is_declared_with_its_source():
    """A part with source "customer" is read as Declared(source="customer"),
    with no value; the secret part and a constant part carry no source."""
    _, declared = FIXTURE_CATALOG.credential_parts("acme", "customer-ids")
    assert declared == (
        Declared("header", "Authorization", True, prefix="Bearer "),
        Declared("header", "x-acme-prod-id", False, source="customer"),
        Declared("header", "x-acme-dev-id", False, source="customer"),
    )
    assert [d.source for d in declared] == ["", "customer", "customer"]
    assert Declared("header", "H", False).source == ""
    _, close = FIXTURE_CATALOG.credential_parts("close", "api-key")
    assert {d.source for d in close} == {""}


def test_the_django_copy_declares_the_customer_parts_of_the_three_apps():
    parts = catalog_parts.load(DJANGO_COPY)
    expected = {
        "axiom": ["x-axiom-org-id"],
        "dbt-cloud": [
            "x-dbt-prod-environment-id",
            "x-dbt-dev-environment-id",
            "x-dbt-user-id",
        ],
        "plane": ["x-workspace-slug"],
    }
    for app, names in expected.items():
        _, declared = parts.credential_parts(app, "api-key")
        assert [d.name for d in declared if d.source == "customer"] == names, app
        assert all(not d.secret and d.value == "" for d in declared if d.source)


KEY = {"type": "bearer", "value": "test-value-1", "header": "Authorization"}
ORG_REF = "acme/customer-id@1.0.0"


def test_check_catalog_secret_takes_part_values_as_an_optional_argument():
    """part_values defaults to None, which is no values: a provider with a
    customer part is then refused, naming part_values."""
    got = placement.check_catalog_secret(URL, KEY, "", ORG_REF, FIXTURE_CATALOG)
    assert got is not None and got[0] == "part_values"
    assert (
        placement.check_catalog_secret(
            URL, KEY, "", ORG_REF, FIXTURE_CATALOG, {"x-acme-org": "org-7f3a"}
        )
        is None
    )
    # A provider with no customer part is unchanged without values.
    close = {"type": "api_key", "value": "test-value-1", "header": "Close-API-Key"}
    assert (
        placement.check_catalog_secret(
            URL, close, "", "close/api-key@1.3.0", FIXTURE_CATALOG
        )
        is None
    )


def test_a_refusal_names_the_part_and_never_the_value():
    for given in ("bad value 7f3a9", "org-\u00e9-7f3a9", "x" * 254):
        got = placement.check_catalog_secret(
            URL, KEY, "", ORG_REF, FIXTURE_CATALOG, {"x-acme-org": given}
        )
        assert got is not None and got[0] == "part_values"
        assert "x-acme-org" in got[1]
        assert given not in got[1] and "7f3a9" not in got[1]
    got = placement.check_catalog_secret(
        URL,
        KEY,
        "",
        ORG_REF,
        FIXTURE_CATALOG,
        {"x-acme-org": "org-7f3a9", "x-extra": "extra-5c1d2"},
    )
    assert got[0] == "part_values" and "x-extra" in got[1]
    assert "extra-5c1d2" not in got[1] and "org-7f3a9" not in got[1]


def test_pushed_placement_problem_applies_part_values_to_a_catalog_server():
    ok = {"x-acme-org": "org-7f3a"}
    assert (
        placement.pushed_placement_problem(
            KEY, URL, None, ORG_REF, FIXTURE_CATALOG, part_values=ok
        )
        is None
    )
    got = placement.pushed_placement_problem(
        KEY, URL, None, ORG_REF, FIXTURE_CATALOG, part_values={}
    )
    assert got is not None and got[0] == "part_values"
    got = placement.pushed_placement_problem(KEY, URL, None, ORG_REF, FIXTURE_CATALOG)
    assert got is not None and got[0] == "part_values"
    pushed = {**KEY, "parts": [{"in": "header", "name": "x-acme-org", "value": "p-1"}]}
    got = placement.pushed_placement_problem(
        pushed, URL, None, ORG_REF, FIXTURE_CATALOG, part_values=ok
    )
    assert got is not None and got[0] == "parts[0].name"


# --- Host selectors (gwc2197, fi-security ruling) -------------------------------


def test_a_host_selector_is_declared_with_its_kind_hosts_and_ports():
    """Declared carries kind, hosts and ports of a customer part that is a host
    selector; an ID part and the secret part carry none."""
    _, declared = FIXTURE_CATALOG.credential_parts("acme", "host-two")
    assert [d.name for d in declared] == ["Authorization", "x-acme-cluster-url"]
    selector = declared[1]
    assert selector.source == "customer"
    assert selector.kind == "host_selector"
    assert tuple(selector.hosts) == ("acme.cloud", "acme.example.net")
    assert tuple(selector.ports) == (8443,)
    _, one = FIXTURE_CATALOG.credential_parts("acme", "host-cloud")
    assert tuple(one[1].hosts) == ("acme.cloud",)
    assert not one[1].ports
    _, both = FIXTURE_CATALOG.credential_parts("acme", "host-and-id")
    assert [d.kind for d in both] == ["", "host_selector", ""]
    assert not both[0].hosts and not both[2].hosts
    assert Declared("header", "H", False).kind == ""


HOST_REF = "acme/host-cloud@1.0.0"
SELECTOR = "x-acme-cluster-url"


def _host(value, ref=HOST_REF, **more):
    return placement.check_catalog_secret(
        URL, KEY, "", ref, FIXTURE_CATALOG, part_values={SELECTOR: value, **more}
    )


def test_a_host_selector_refusal_names_the_part_and_never_the_value():
    for given in (
        "https://abc123.evil-7f3a9.example.com",
        "https://abc123.acme.cloud@evil-7f3a9.example.com",
        "http://abc123-7f3a9.acme.cloud",
        "https://abc123-7f3a9.acme.cloud/?q=1",
    ):
        got = _host(given)
        assert got is not None and got[0] == "part_values", given
        assert SELECTOR in got[1]
        assert given not in got[1] and "7f3a9" not in got[1]


def test_a_host_selector_part_is_checked_beside_an_id_part():
    ref = "acme/host-and-id@1.0.0"
    assert _host("https://abc123.acme.cloud", ref, **{"x-acme-org": "org-1"}) is None
    got = _host("https://evil.example.com", ref, **{"x-acme-org": "org-1"})
    assert got is not None and got[0] == "part_values"
