"""agentcc_mcp_migrate_secrets on whole orgs: who gets access.default=allow,
the date it goes by, what it prints, and a second run. All tokens are made up."""

import json
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone
from structlog.testing import capture_logs

from accounts.models import Organization
from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services import mcp_credentials as vault
from agentcc.services.connector_catalog_parts import CatalogParts, Declared

COMMAND = "agentcc_mcp_migrate_secrets"
TOKEN = "synthetic-migrate-value-0001"
OLD_TOKEN = "synthetic-migrate-value-0000"
SERVER = {"url": "https://tools.example.test/mcp", "transport": "http"}
NEW_PATH = {**SERVER, "url": "https://tools.example.test/v2/mcp"}
OTHER = {**SERVER, "url": "https://other.example.test/mcp"}
NO_URL = {"transport": "http"}
NOT_A_URL = {**SERVER, "url": "tools.example.test/mcp"}
WITH_TOKEN = {**SERVER, "auth": {"type": "bearer", "token": TOKEN}}
VAULT = timezone.now() - timedelta(days=30)
BEFORE, AFTER = VAULT - timedelta(days=30), VAULT + timedelta(days=10)
COUNTS = (
    "Orgs that had MCP servers before the vault: {before} ({opened} would get "
    "mcp.access.default=allow, {stated} already state a default, {gone} have no "
    "server that matches one of those and are not opened). Orgs with MCP servers "
    "only since then: {later} (not opened)."
)
NOT_OPENED = (
    "org {org}: {servers} MCP server(s) now, --apply does not set "
    "mcp.access.default: none of them matches a server from before the vault"
)
NAME = "findme-server"
EARLY = "2020-01-01T00:00:00+00:00"

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


@pytest.fixture(autouse=True)
def pushes():
    with patch(
        "agentcc.services.config_push.push_org_config", return_value=True
    ) as push:
        yield push


def _org(name, *versions):
    """An org with one config version per (created, mcp); the last is active."""
    org = Organization.objects.create(name=name)
    for number, (created, mcp) in enumerate(versions, 1):
        row = AgentccOrgConfig.no_workspace_objects.create(
            organization=org, version=number, is_active=number == len(versions), mcp=mcp
        )
        AgentccOrgConfig.no_workspace_objects.filter(pk=row.pk).update(
            created_at=created
        )
    return org


def _servers(**servers):
    return {"enabled": True, "servers": servers}


def _run(*flags, before=VAULT.isoformat(), **options):
    """Whether the command passed, and all it printed."""
    out = StringIO()
    options = {"servers_before": before, "stdout": out, "stderr": out, **options}
    try:
        call_command(COMMAND, *flags, **options)
    except CommandError as error:
        return False, out.getvalue() + str(error)
    return True, out.getvalue()


def _mcp(org):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=org, is_active=True
    ).mcp


def _state():
    """Every config version and credential, to compare two moments."""
    configs = AgentccOrgConfig.no_workspace_objects.order_by("pk")
    credentials = AgentccMCPCredential.objects.order_by("pk")
    return (
        list(configs.values_list("pk", "version", "is_active", "mcp")),
        list(credentials.values_list("pk", "version", "status")),
    )


def test_who_gets_the_access_default():
    older = _org("older", (BEFORE, _servers(tools=SERVER)))
    newer = _org("newer", (AFTER, _servers(tools=SERVER)))
    stated = _org(
        "stated", (BEFORE, {**_servers(tools=SERVER), "access": {"default": "deny"}})
    )
    # Nothing of what these two have now was open before the vault.
    again = _org(
        "again",
        (BEFORE, _servers(old=SERVER)),
        (BEFORE + timedelta(days=1), _servers()),
        (AFTER, _servers(new=OTHER)),
    )
    removed = _org("removed", (BEFORE, _servers(old=SERVER)), (AFTER, _servers()))
    ok, text = _run()
    assert ok, text
    assert COUNTS.format(before=4, opened=1, stated=1, gone=2, later=1) in text
    assert _run("--apply")[0]
    assert _mcp(older)["access"] == {"default": "allow"}
    assert "access" not in _mcp(newer)
    assert _mcp(stated)["access"] == {"default": "deny"}
    assert "access" not in _mcp(again)
    assert "access" not in _mcp(removed)
    assert _run("--check")[0]


@pytest.mark.parametrize(
    ("now", "opened"),
    [
        ({"old": SERVER, "new": OTHER}, True),
        ({"renamed": SERVER}, True),
        ({"old": NEW_PATH}, True),
        ({"old": OTHER}, False),
        ({"new": NEW_PATH}, False),
    ],
    ids=["beside a newer one", "new id", "new path", "id reused", "other server"],
)
def test_which_servers_count_as_from_before_the_vault(now, opened):
    org = _org("one", (BEFORE, _servers(old=SERVER)), (AFTER, _servers(**now)))
    assert _run("--check")[0] is not opened
    assert _run("--apply")[0]
    assert ("access" in _mcp(org)) is opened
    assert _run("--check")[0]


@pytest.mark.parametrize("server", [NO_URL, NOT_A_URL], ids=["no url", "not a url"])
def test_a_server_without_a_readable_address_opens_nothing(server):
    org = _org("one", (BEFORE, _servers(old=server)), (AFTER, _servers(old=server)))
    ok, text = _run("--check")
    assert ok, text
    assert _run("--apply")[0]
    assert "access" not in _mcp(org)


def test_the_dry_run_names_each_org_with_no_server_from_before_the_vault():
    old = (BEFORE, _servers(oldname=SERVER))
    replaced = _org("replaced", old, (AFTER, _servers(newname=OTHER, second=OTHER)))
    removed = _org("removed", old, (AFTER, _servers()))
    unreadable = _org("unreadable", (BEFORE, _servers(oldname=NOT_A_URL)))
    _org("older", old)
    _org("newer", (AFTER, _servers(newname=SERVER)))
    ok, text = _run()
    assert ok, text
    lines = [line for line in text.splitlines() if "does not set" in line]
    assert sorted(lines) == sorted(
        NOT_OPENED.format(org=org.pk, servers=servers)
        for org, servers in ((replaced, 2), (removed, 0), (unreadable, 1))
    )
    counts = {"before": 4, "opened": 1, "stated": 0, "gone": 3, "later": 1}
    assert COUNTS.format(**counts) in text
    for name in ("oldname", "newname", "example.test", "replaced", "unreadable"):
        assert name not in text


def test_check_passes_when_no_server_from_before_the_vault_is_left():
    old = (BEFORE, _servers(old=SERVER))
    _org("replaced", old, (AFTER, _servers(new=OTHER)))
    _org("removed", old, (AFTER, _servers()))
    ok, text = _run("--check")
    assert ok, text


@pytest.mark.parametrize("flags", [(), ("--check",)])
def test_a_run_prints_the_date_it_uses_and_its_source(flags):
    _org("newer", (AFTER, _servers(tools=SERVER)))
    ok, text = _run(*flags)
    assert ok, text
    assert f"before {VAULT.isoformat()} (from --servers-before)" in text
    ok, text = _run(*flags, before=None)
    assert "when migration prism.0042_agentcc_mcp_credential was applied" in text


def test_an_early_date_moves_the_tokens_and_opens_nothing():
    org = _org("older", (BEFORE, _servers(tools=WITH_TOKEN)))
    counts = {"before": 1, "opened": 1, "stated": 0, "gone": 0, "later": 0}
    assert COUNTS.format(**counts) in _run()[1]
    dry = _run(before=EARLY)[1]
    counts = {"before": 0, "opened": 0, "stated": 0, "gone": 0, "later": 1}
    assert COUNTS.format(**counts) in dry
    applied = _run("--apply", before=EARLY)
    assert applied[0], "the command failed"
    mcp = _mcp(org)
    assert "access" not in mcp
    assert "auth" not in mcp["servers"]["tools"]
    row = AgentccMCPCredential.objects.get(organization=org)
    assert mcp["servers"]["tools"]["credential"]["credential_id"] == str(row.pk)
    assert _run("--check", before=EARLY)[0]
    # Without that date the check still asks for the access default.
    ok, text = _run("--check")
    assert not ok and "1 org(s) still need mcp.access.default" in text
    assert (TOKEN in dry + applied[1] + text) is False


def test_a_second_apply_changes_nothing(pushes):
    _org(
        "older",
        (BEFORE, _servers(tools=WITH_TOKEN, gone=WITH_TOKEN)),
        (AFTER, _servers(tools=WITH_TOKEN)),
    )
    assert _run("--apply")[0]
    first, pushed = _state(), pushes.call_count
    assert (TOKEN in json.dumps(first, default=str)) is False
    assert pushed == 1
    assert _run("--apply")[0]
    assert (_state() == first) is True
    assert pushes.call_count == pushed


@pytest.mark.parametrize("flags", [(), ("--check",), ("--apply",)])
def test_a_run_for_all_orgs_names_no_server(flags):
    # The writer refuses the first org's new version, the vault the second's token.
    server = {**WITH_TOKEN, "timeout_ms": "30000"}
    refused = _org("refused", (BEFORE, _servers(**{NAME: server})))
    failed = _org("failed", (BEFORE, _servers(**{NAME: WITH_TOKEN})))
    store = vault.store

    def refuse_one(org, server_id, *args, **kwargs):
        if org.pk == failed.pk:
            raise vault.MCPCredentialExists(f"{server_id} already has one")
        return store(org, server_id, *args, **kwargs)

    with patch.object(vault, "store", refuse_one), capture_logs() as logs:
        text = _run(*flags)[1]
    assert str(refused.pk) in text and str(failed.pk) in text
    assert NAME not in text + str(logs)
    assert "example.test" not in text + str(logs)
    assert (TOKEN in text + str(logs)) is False
    if flags == ("--check",):
        assert f"org {refused.pk} v1: 1 plaintext MCP secret(s)" in text
    if flags == ("--apply",):
        # A second run has nothing left to refuse for the first org.
        assert (
            f"org {refused.pk}: the writer refused a new version (MCPConfigRejected, invalid);"
            in text
        )
        assert text.count("run with --org for the full text") == 1


@pytest.mark.parametrize("flag", ["--check", "--apply"])
def test_a_run_for_one_org_names_its_servers(flag):
    org = _org("one", (BEFORE, _servers(**{NAME: {**WITH_TOKEN, "timeout_ms": "3"}})))
    text = _run(flag, org=str(org.pk))[1]
    assert f"mcp.servers.{NAME}" in text
    assert "run with --org" not in text
    assert (TOKEN in text) is False


def test_an_org_with_a_value_that_does_not_fit_does_not_stop_the_others():
    from django.db import DataError

    pair = [_org(name, (BEFORE, _servers(tools=WITH_TOKEN))) for name in ("a", "b")]
    first, second = sorted(pair, key=lambda org: org.pk)  # the command's order
    before_first = _mcp(first)
    real_store = vault.store

    def fail_first(org, *args, **kwargs):
        if org.pk == first.pk:
            raise DataError(f"value too long for {NAME}")
        return real_store(org, *args, **kwargs)

    with patch.object(vault, "store", side_effect=fail_first):
        ok, text = _run("--apply")
        assert not ok
        assert f"org {first.pk}: not migrated: DataError, run with --org" in text
        assert f"1 org(s) not migrated: {first.pk}" in text
        assert NAME not in text
        assert (_mcp(first) == before_first) is True
        assert not AgentccMCPCredential.objects.filter(organization=first).exists()
        assert "credential" in _mcp(second)["servers"]["tools"]
        assert "too long" in _run("--apply", org=str(first.pk))[1]


def test_an_org_with_a_server_id_over_64_chars_migrates_cleanly():
    long_id = "legacy-" + "s" * 70
    org = _org(
        "long-id", (AFTER, _servers(**{long_id: WITH_TOKEN, "tools": WITH_TOKEN}))
    )
    ok, text = _run("--apply", org=str(org.pk))
    assert ok, text
    assert TOKEN not in text
    rows = list(AgentccMCPCredential.objects.filter(organization=org))
    by_status = {row.status: row for row in rows}
    assert set(by_status) == {"active", "revoked"}
    assert by_status["active"].server_id == "tools"
    assert len(by_status["revoked"].server_id) <= 64
    assert by_status["revoked"].label.startswith(
        "Kept from the org config, not accepted by the vault, never sent:"
    )
    assert "auth" not in _mcp(org)["servers"][long_id]
    assert "credential" not in _mcp(org)["servers"][long_id]
    assert _run("--check", org=str(org.pk))[0]
    assert _run("--remove-kept", "--apply", before=None, org=str(org.pk))[0]
    assert not AgentccMCPCredential.objects.filter(
        organization=org, status="revoked"
    ).exists()


def _connector(ref, **secret):
    held = {"type": "api_key", "in": "header", "value": TOKEN, **secret}
    credential = {"mode": "shared", "state": "active", "secret": held}
    return {**SERVER, "catalog_ref": ref, "credential": credential}


@pytest.fixture
def catalog():
    part = Declared("header", "X-Tool-Key", True)
    parts = CatalogParts({("tool", "key"): ("1.0.0", (part,))})
    with patch.object(vault, "_connector_catalog_parts", return_value=parts):
        yield


def test_a_connector_key_moves_to_the_vault(catalog, pushes):
    server = _connector("tool/key@1.0.0", name="X-Tool-Key")
    org = _org("connector", (AFTER, _servers(tool=server)))
    assert "(1 active, 0 revoked)" in _run()[1]
    ok, text = _run("--apply")
    assert ok, "the command failed"
    row = AgentccMCPCredential.objects.get(organization=org)
    assert (row.status, row.header_name) == ("active", "X-Tool-Key")
    assert _mcp(org)["servers"]["tool"]["credential"] == {
        "mode": "shared",
        "credential_id": str(row.pk),
        "state": "active",
    }
    assert pushes.call_count == 1
    assert (TOKEN in text + json.dumps(_state(), default=str)) is False


def test_an_older_connector_key_is_kept_revoked_and_not_sent(catalog, pushes):
    old = _connector("tool/key@1.0.0", name="X-Tool-Key", value=OLD_TOKEN)
    new = _connector("tool/key@1.0.0", name="X-Tool-Key")
    org = _org(
        "older key",
        (AFTER, _servers(tool=old, gone=old)),
        (AFTER, _servers(tool=new)),
    )
    assert "(1 active, 1 revoked)" in _run()[1]
    assert _run("--apply")[0]
    rows = AgentccMCPCredential.objects.filter(organization=org)
    # One credential for each server; the active version's key wins.
    assert dict(rows.values_list("server_id", "status")) == {
        "tool": "active",
        "gone": "revoked",
    }
    assert rows.count() == 2
    kept = vault.decrypt_token(rows.get(server_id="tool").encrypted_secret)
    assert (kept == TOKEN) is True
    assert list(_mcp(org)["servers"]) == ["tool"]
    text = json.dumps(_state(), default=str)
    assert (TOKEN in text or OLD_TOKEN in text) is False


def test_an_unreadable_catalog_moves_no_connector_key(pushes):
    held = _connector("tool/key@1.0.0", name="X-Tool-Key")
    first = _org("connector", (AFTER, _servers(tool=held)))
    second = _org("own server", (AFTER, _servers(tools=WITH_TOKEN)))
    with patch.object(vault, "_connector_catalog_parts", return_value=None):
        dry_ok, dry = _run()
        ok, text = _run("--apply")
    # The dry run goes on after the organization it cannot check.
    assert not dry_ok and f"org {first.pk}: cannot be checked" in dry
    assert f"org {second.pk}: would store 1 credential(s) (1 active" in dry
    assert "1 org(s) to migrate" in dry
    assert "1 org(s) cannot be checked, and are in none of the counts" in dry
    assert not ok and f"org {first.pk}: not migrated" in text
    assert (_mcp(first)["servers"]["tool"] == held) is True
    assert not AgentccMCPCredential.objects.filter(organization=first).exists()
    assert _mcp(second)["servers"]["tools"]["credential"]["state"] == "active"


def test_a_push_the_gateway_did_not_confirm_is_shown(pushes):
    org = _org("not confirmed", (AFTER, _servers(tools=WITH_TOKEN)))
    pushes.return_value = False
    ok, text = _run("--apply")
    assert ok
    assert f"org {org.pk}: v2 is saved, but the gateway did not confirm it" in text
    assert f"1 org(s) saved, but not confirmed by the gateway: {org.pk}" in text


def test_a_refused_key_the_vault_already_replaced_is_not_reported(catalog, pushes):
    org = _org("replaced", (AFTER, _servers(tool=SERVER)))
    row = vault.store(
        org,
        "tool",
        vault.new_secret(vault.Kind.BEARER, OLD_TOKEN),
        actor=None,
        origin=vault.origin_of(SERVER["url"]),
    )
    held = _connector("gone/key@1.0.0", name="X-Tool-Key")
    held["credential"]["credential_id"] = str(row.pk)
    AgentccOrgConfig.no_workspace_objects.filter(organization=org).update(
        mcp=_servers(tool=held)
    )
    assert "add again" not in _run()[1]
    assert "add again" not in _run("--apply")[1]
    row.refresh_from_db()
    assert row.status == "active"


def test_a_connector_from_after_the_vault_opens_no_access(catalog):
    server = _connector("tool/key@1.0.0", name="X-Tool-Key")
    org = _org("newer", (AFTER, _servers(tool=server)))
    assert ", set mcp.access.default=allow" not in _run()[1]
    assert _run("--apply")[0]
    assert "access" not in _mcp(org)
    assert _mcp(org)["servers"]["tool"]["credential"]["credential_id"]


def test_a_second_apply_changes_nothing_for_a_connector(catalog, pushes):
    _org(
        "again",
        (AFTER, _servers(tool=_connector("tool/key@1.0.0", name="X-Tool-Key"))),
    )
    assert _run("--apply")[0]
    first, pushed = _state(), pushes.call_count
    assert "Nothing to migrate." in _run()[1]
    assert _run("--apply")[0]
    assert (_state() == first) is True
    assert pushes.call_count == pushed == 1
    # --check compares with the same --servers-before, as every run here does.
    assert _run("--check", before=VAULT.isoformat())[0]


def test_an_auth_that_works_today_is_not_revoked(catalog, pushes):
    # The push sends an inline auth as it is, with no catalog rule.
    in_use = {**WITH_TOKEN, "catalog_ref": "tool/key@1.0.0"}
    org = _org("in use", (AFTER, _servers(tool=in_use)))
    before = _state()
    ok, text = _run()
    assert not ok and f"org {org.pk}: cannot be checked" in text
    ok, text = _run("--apply", org=str(org.pk))
    assert not ok and "not migrated: tool: its auth reaches the server today" in text
    assert (TOKEN in text) is False
    assert (_state() == before) is True
    assert pushes.call_count == 0


def test_a_url_that_does_not_parse_takes_no_placed_key():
    secret = vault.new_secret(
        vault.Kind.API_KEY, TOKEN, placement=vault.QUERY, name="key"
    )
    held = {**SERVER, "url": "https://[x]/mcp"}
    assert vault.unplaceable(_servers(tool=held), "tool", secret)
    assert not vault.unplaceable(_servers(tool=SERVER), "tool", secret)


@pytest.mark.parametrize(
    "server",
    [
        _connector("tool/key@2.0.0", name="X-Tool-Key"),
        _connector("tool/key@1.0.0", name="X-Old-Key"),
        _connector("gone/key@1.0.0", name="X-Tool-Key"),
        {
            **_connector("tool/key@1.0.0", name="X-Tool-Key"),
            "part_values": {"X-Else": "a"},
        },
    ],
    ids=[
        "another major version",
        "another header",
        "no longer in the catalog",
        "a part the catalog does not have",
    ],
)
def test_a_key_the_gateway_would_refuse_is_kept_revoked(catalog, pushes, server):
    org = _org("changed", (AFTER, _servers(tool=server, tools=WITH_TOKEN)))
    why = "because the gateway would refuse them there: remove and add again tool"
    dry = _run()[1]
    assert "(1 active, 1 revoked)" in dry
    assert f"1 of the active config's secret(s) would be stored revoked, {why}" in dry
    ok, text = _run("--apply")
    assert ok and f"1 of the active config's secret(s) stored revoked, {why}" in text
    # The writer took the new version, and it was pushed.
    assert "active config now v2" in text and pushes.call_count == 1
    rows = AgentccMCPCredential.objects.filter(organization=org)
    assert dict(rows.values_list("server_id", "status")) == {
        "tool": "revoked",
        "tools": "active",
    }
    assert _mcp(org)["servers"]["tool"]["credential"]["state"] == "revoked"
    after = _state()
    assert _run("--check")[0] and _run("--apply")[0]
    assert (_state() == after) is True
    assert (TOKEN in dry + text) is False
