"""Count-only collector resolver, with recorded ClickHouse queries and stub PII engines."""

import hashlib
import hmac
import io
import json
import re
import threading
import time
import uuid
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from structlog.testing import capture_logs

from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2 import collector_end_users as resolver
from tracer.services.clickhouse.v2.curated_writer import CuratedEndUser
from tracer.services.clickhouse.v2.deterministic_id import deterministic_end_user_id
from tracer.tasks import collector_end_users as activity_module
from tracer.tasks.collector_end_users import resolve_collector_end_users
from tracer.tests.id_tokens import TEST_ID_TOKEN_SECRET, expected_id_token
from tracer.utils import create_otel_span as otel_span_module
from tracer.utils import id_signer_fingerprint as fp
from tracer.utils import pii_scrubber, pii_settings
from tracer.utils.create_otel_span import (
    create_single_otel_span,
    derive_collector_end_user,
)
from tracer.utils.otel import get_user_id_type
from tracer.utils.pii_scrubber import PIIScrubError
from tracer.utils.pii_settings import PIISettingUnresolved, pii_redaction_for_project

ROOT = Path(__file__).resolve().parents[2]
CMD = "resolve_collector_end_users"
EMAIL = "jane.doe@example.com"
TOKEN = "<EMAIL_ADDRESS>"
ID_TOKEN_PURPOSE = "tracer.span-row.id-token.v1"
KEY_A = "collector-end-user-test-key-a-" + "a" * 40
KEY_B = "collector-end-user-test-key-b-" + "b" * 40
ORG = "0b7e4d21-3c5a-4f8e-b6d9-2a1c8e7f5b30"
US = 1_000_000
HOUR_US = 3_600 * US
NOW_US = 1_795_000_000 * US
DAY = date(2026, 11, 20)
STATE_KEYS = [resolver.LOCK_KEY, resolver.WATERMARK_KEY, resolver.GAUGE_CURSOR_KEY]
_EMAIL_PATTERN = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


class _FakeClient:
    """Record even unanswered SQL: a query failure can otherwise look like a skip."""

    def __init__(self):
        self.answers = {}
        self.statements = []
        self.unknown = []

    def answer(self, sql, response):
        self.answers[sql] = response

    def query(self, sql, parameters=None, settings=None, external_data=None):
        parameters = dict(parameters or {})
        self.statements.append(("query", sql, parameters, dict(settings or {})))
        if sql not in self.answers:
            self.unknown.append(sql)
        reply = self.answers.get(sql, [])
        rows = reply(sql, parameters) if callable(reply) else reply
        return SimpleNamespace(result_rows=list(rows))

    def command(self, sql, parameters=None, settings=None, external_data=None):
        self.statements.append(("command", sql, parameters, settings))

    def commands(self):
        return [sql for kind, sql, _p, _s in self.statements if kind == "command"]

    def close(self):
        return None


@pytest.fixture(autouse=True)
def _clean_resolver_state(settings):
    settings.ID_TOKEN_SECRET = TEST_ID_TOKEN_SECRET
    cache.delete_many(STATE_KEYS)
    yield
    cache.delete_many(STATE_KEYS)


@pytest.fixture
def fake_ch(monkeypatch):
    traces = mock.Mock()
    traces.using.return_value.filter.return_value.values_list.return_value = []
    monkeypatch.setattr(Trace, "all_objects", traces)
    client = _FakeClient()
    monkeypatch.setattr(resolver, "_new_client", lambda: client)
    client.answer(resolver._CH_NOW_SQL, [(NOW_US,)])
    yield client
    assert client.unknown == []


@pytest.fixture
def enabled(settings):
    settings.TRACER_COLLECTOR_END_USER_RESOLVE_ENABLED = True


def _project(pid=None, *, trace_type="observe", deleted=False, simulation=None):
    pid = pid or str(uuid.uuid4())
    return SimpleNamespace(
        pk=pid,
        id=uuid.UUID(pid),
        name="collector-project",
        organization_id=ORG,
        workspace_id=None,
        metadata={},
        trace_type=trace_type,
        deleted=deleted,
        simulation_agent_id=simulation,
    )


def _new_run(*, deadline_s=200.0, knobs=None):
    values = resolver._knobs()
    values.update(knobs or {})
    token = uuid.uuid4().hex
    assert resolver.acquire_lease(
        resolver.LOCK_KEY, token, lease_s=values["LOCK_LEASE_S"]
    )
    return resolver._Run(values, time.monotonic() + deadline_s, token, ch_now_us=NOW_US)


def _attribute_row(**values):
    row = {name: 0 if "_has_" in name else "" for name in resolver._ATTRIBUTE_FIELDS}
    row["overflow_valid"] = 1
    row.update(values)
    return row


def _step_b_row(**values):
    row = {
        "trace_id": str(uuid.UUID(int=1)),
        "kh": 7,
        "read_version": 5_000,
        "latest_rows": 1,
        "stamp_ok": 1,
        "live_null": 1,
        **_attribute_row(uid_has_s=1, uid_s="customer-7"),
        **values,
    }
    row["candidates"] = [tuple(row[name] for name in resolver._CANDIDATE_FIELDS)]
    return tuple(row[name] for name in resolver._STEP_B_FIELDS)


def _scrub(text, *, strict=False):
    return _EMAIL_PATTERN.sub(TOKEN, text)


def _find(*, text, **_kwargs):
    return [
        SimpleNamespace(
            entity_type="EMAIL_ADDRESS", start=hit.start(), end=hit.end(), score=1
        )
        for hit in _EMAIL_PATTERN.finditer(text)
    ]


@pytest.fixture
def engines():
    analyzer = mock.Mock()
    analyzer.analyze = mock.Mock(side_effect=_find)
    with (
        mock.patch.object(pii_scrubber, "_ensure_engines", return_value=True),
        mock.patch.object(pii_scrubber, "_analyzer", analyzer),
        mock.patch.object(
            pii_scrubber, "scrub_pii_in_string", side_effect=_scrub
        ) as scrub,
    ):
        yield scrub


@pytest.fixture
def engine(settings, monkeypatch, fake_ch, engines):
    settings.TRACER_COLLECTOR_END_USER_LAG_S = 0
    project = _project()
    monkeypatch.setattr(resolver, "_load_projects", lambda ids: {project.pk: project})
    monkeypatch.setattr(resolver, "_parity", lambda: "ok")
    monkeypatch.setattr(pii_settings, "pii_redaction_for_project", lambda p: True)
    fake_ch.answer(resolver._STEP_A_SQL, [(project.pk,)])
    fake_ch.answer(resolver._DAYS_SQL, [(DAY,)])
    fake_ch.answer(resolver._SIM_TRACES_SQL, [])
    fake_ch.answer(resolver._END_USER_STATES_SQL, [])
    fake_ch.answer(resolver._GAUGE_UNITS_SQL, [])
    return project


def _fingerprint_of(secret):
    salt = f"{ID_TOKEN_PURPOSE}:fingerprint"
    key = hashlib.sha256((salt + secret).encode()).digest()
    return hmac.new(key, b"v1", hashlib.sha256).hexdigest()[:16]


class _SharedCache:
    client = object()

    def __init__(self):
        self.values = {}
        self.timeouts = {}
        self.calls = []

    def add(self, key, value, timeout):
        self.calls.append(("add", key))
        if key in self.values:
            return False
        self.values[key] = value
        self.timeouts[key] = timeout
        return True

    def get(self, key, default=None):
        return self.values.get(key, default)

    def set(self, key, value, timeout):
        self.calls.append(("set", key))
        self.values[key] = value
        self.timeouts[key] = timeout

    def touch(self, key, timeout):
        self.calls.append(("touch", key))
        self.timeouts[key] = timeout
        return key in self.values

    def get_many(self, keys):
        return {key: self.values[key] for key in keys if key in self.values}


class _BrokenCache(_SharedCache):
    def get(self, key, default=None):
        raise ConnectionError("cache down")

    get_many = get


@pytest.fixture
def shared(monkeypatch):
    store = _SharedCache()
    monkeypatch.setattr(fp, "cache", store)
    return store


def _publish(settings, secret, role):
    settings.ID_TOKEN_SECRET = secret
    fp.publish_once(role)


def _fingerprint(settings, secret):
    settings.ID_TOKEN_SECRET = secret
    return fp.id_signer_fingerprint()


def test_the_fingerprint_purpose_is_the_id_token_purpose():
    assert fp._ID_TOKEN_PURPOSE == otel_span_module._ID_TOKEN_PURPOSE


def test_the_fingerprint_is_short_hex_and_is_no_token(settings):
    fingerprint = _fingerprint(settings, KEY_A)
    assert re.fullmatch(r"[0-9a-f]{16}", fingerprint)
    sign = otel_span_module._id_signer("any-project")
    assert fingerprint not in (sign("v1"), sign(""))
    assert fingerprint != _fingerprint(settings, KEY_B)


def test_web_and_worker_publishers_with_one_key_give_the_resolver_ok(settings, shared):
    _publish(settings, KEY_A, fp.ROLE_WEB)
    _publish(settings, KEY_A, fp.ROLE_WORKER)
    assert fp.id_signer_parity(own_roles={fp.ROLE_WORKER}) == fp.PARITY_OK
    assert fp.id_signer_parity(own_roles=()) == fp.PARITY_OK


@pytest.mark.parametrize("role", [fp.ROLE_WORKER, fp.ROLE_INGEST, fp.ROLE_WEB])
def test_a_process_never_confirms_its_key_against_its_own_publication(
    settings, shared, role
):
    _publish(settings, KEY_A, role)
    _publish(settings, KEY_A, fp.ROLE_WORKER)
    assert fp.id_signer_parity(own_roles={role}) == fp.PARITY_ABSENT_PEER


def test_a_split_cache_leaves_the_resolver_without_a_peer(settings, monkeypatch):
    monkeypatch.setattr(fp, "cache", _SharedCache())
    _publish(settings, KEY_A, fp.ROLE_WEB)
    monkeypatch.setattr(fp, "cache", _SharedCache())
    _publish(settings, KEY_A, fp.ROLE_WORKER)
    assert fp.id_signer_parity(own_roles={fp.ROLE_WORKER}) == fp.PARITY_ABSENT_PEER


@pytest.mark.parametrize(("first", "second"), [(KEY_A, KEY_B), (KEY_B, KEY_A)])
def test_two_keys_conflict_whichever_publishes_first(settings, shared, first, second):
    _publish(settings, first, fp.ROLE_WEB)
    _publish(settings, second, fp.ROLE_INGEST)
    settings.ID_TOKEN_SECRET = KEY_A
    assert fp.id_signer_parity(own_roles={fp.ROLE_WORKER}) == fp.PARITY_CONFLICT
    assert shared.timeouts[fp.ID_SIGNER_FP_CONFLICT_KEY] == fp.FP_TTL_SECONDS


def test_every_key_expires_and_parity_recovers_once_the_old_key_is_gone(
    settings, shared
):
    _publish(settings, KEY_A, fp.ROLE_WEB)
    _publish(settings, KEY_B, fp.ROLE_WEB)
    assert set(shared.timeouts.values()) == {1800}
    assert fp.ID_SIGNER_FP_CONFLICT_KEY in shared.timeouts
    shared.values.clear()
    _publish(settings, KEY_A, fp.ROLE_WEB)
    _publish(settings, KEY_A, fp.ROLE_WORKER)
    assert fp.id_signer_parity(own_roles={fp.ROLE_WORKER}) == fp.PARITY_OK


def test_a_matching_publisher_refreshes_and_a_different_one_never_overwrites(
    settings, shared
):
    web_key = fp.id_signer_fp_key(fp.ROLE_WEB)
    _publish(settings, KEY_A, fp.ROLE_WEB)
    _publish(settings, KEY_A, fp.ROLE_WEB)
    assert ("touch", web_key) in shared.calls
    _publish(settings, KEY_B, fp.ROLE_WEB)
    assert shared.values[web_key] == _fingerprint(settings, KEY_A)
    assert ("set", web_key) not in shared.calls
    assert fp.ID_SIGNER_FP_CONFLICT_KEY in shared.values


def test_the_fingerprint_keys_on_the_id_token_secret_not_on_secret_key(settings):
    settings.ID_TOKEN_SECRET = KEY_A
    settings.SECRET_KEY = KEY_B + "-django-1"
    first = fp.id_signer_fingerprint()
    settings.SECRET_KEY = KEY_B + "-django-2"
    assert fp.id_signer_fingerprint() == first == _fingerprint_of(KEY_A)
    settings.ID_TOKEN_SECRET = KEY_B
    assert fp.id_signer_fingerprint() == _fingerprint_of(KEY_B) != first


def test_one_secret_key_with_two_token_secrets_is_never_ok(settings, shared):
    settings.SECRET_KEY = KEY_B + "-django"
    _publish(settings, KEY_A, fp.ROLE_WEB)
    _publish(settings, KEY_A, fp.ROLE_INGEST)
    settings.ID_TOKEN_SECRET = KEY_B
    assert fp.id_signer_parity(own_roles={fp.ROLE_WORKER}) == fp.PARITY_MISMATCH
    shared.values.clear()
    settings.SECRET_KEY = KEY_B + "-django-web"
    _publish(settings, KEY_A, fp.ROLE_WEB)
    settings.SECRET_KEY = KEY_B + "-django-ingest"
    _publish(settings, KEY_A, fp.ROLE_INGEST)
    settings.SECRET_KEY = KEY_B + "-django-resolver"
    settings.ID_TOKEN_SECRET = KEY_A
    assert fp.id_signer_parity(own_roles={fp.ROLE_WORKER}) == fp.PARITY_OK


def test_without_a_token_secret_parity_is_unkeyed_and_never_ok(settings, shared):
    _publish(settings, "", fp.ROLE_WEB)
    _publish(settings, "", fp.ROLE_INGEST)
    assert shared.values[fp.id_signer_fp_key(fp.ROLE_WEB)] == fp.UNKEYED_MARKER
    assert fp.id_signer_parity(own_roles={fp.ROLE_WORKER}) == fp.PARITY_UNKEYED
    assert fp.id_signer_parity(own_roles=()) == fp.PARITY_UNKEYED
    settings.ID_TOKEN_SECRET = KEY_A
    assert fp.id_signer_parity(own_roles={fp.ROLE_WORKER}) == fp.PARITY_MISMATCH


def test_a_fingerprint_published_under_the_v1_key_never_confirms(settings, shared):
    settings.ID_TOKEN_SECRET = KEY_A
    for role in (fp.ROLE_WEB, fp.ROLE_INGEST):
        shared.values[f"tracer:id-signer-fp:v1:{role}"] = fp.id_signer_fingerprint()
    assert fp.id_signer_parity(own_roles=()) == fp.PARITY_ABSENT


def test_parity_reasons_for_a_missing_or_different_key(settings, shared):
    settings.ID_TOKEN_SECRET = KEY_A
    assert fp.id_signer_parity(own_roles=()) == fp.PARITY_ABSENT
    shared.values[fp.id_signer_fp_key(fp.ROLE_WEB)] = _fingerprint(settings, KEY_B)
    settings.ID_TOKEN_SECRET = KEY_A
    assert fp.id_signer_parity(own_roles=()) == fp.PARITY_MISMATCH


def test_a_local_cache_is_unshared_and_an_unreadable_one_is_read_failed(
    settings, monkeypatch
):
    monkeypatch.setattr(fp, "cache", object())
    assert fp.id_signer_parity(own_roles=()) == fp.PARITY_UNSHARED
    monkeypatch.setattr(fp, "cache", _BrokenCache())
    fingerprint = _fingerprint(settings, KEY_A)
    with capture_logs() as logs:
        assert fp.id_signer_parity(own_roles=()) == fp.PARITY_READ_FAILED
        fp.publish_once(fp.ROLE_WEB)
    assert logs
    assert fingerprint not in json.dumps(logs, default=str)
    assert {entry["error_type"] for entry in logs} == {"ConnectionError"}


@pytest.fixture
def publisher(monkeypatch, settings):
    """The publisher with its thread stood in for, and the resolver flag on
    (the publisher does nothing while it is off)."""
    settings.TRACER_COLLECTOR_END_USER_RESOLVE_ENABLED = True
    thread = mock.Mock()
    monkeypatch.setattr(fp, "threading", SimpleNamespace(Thread=thread))
    monkeypatch.setattr(fp, "_publisher", [])
    monkeypatch.setattr(fp, "_process_roles", set())
    monkeypatch.setattr(fp, "_wake", threading.Event())
    return thread


def test_the_publisher_starts_one_daemon_thread_and_no_cache_call_inline(
    publisher, shared
):
    fp.start_fingerprint_publisher(fp.ROLE_WEB)
    fp.start_fingerprint_publisher(fp.ROLE_WEB)
    assert not fp._wake.is_set()
    fp.start_fingerprint_publisher(fp.ROLE_INGEST)
    fp.start_fingerprint_publisher("not-a-role")
    publisher.assert_called_once()
    publisher.return_value.start.assert_called_once()
    assert publisher.call_args.kwargs["daemon"] is True
    assert fp.process_publisher_roles() == {fp.ROLE_WEB, fp.ROLE_INGEST}
    assert fp._wake.is_set()
    assert shared.calls == []


def test_the_publisher_does_nothing_while_the_resolver_flag_is_off(
    publisher, shared, settings
):
    """Only the resolver reads the fingerprints, so a deploy with the flag off
    starts no publisher thread, records no role and writes nothing to the
    cache. Fails if the flag check in ``start_fingerprint_publisher`` goes."""
    settings.TRACER_COLLECTOR_END_USER_RESOLVE_ENABLED = False

    for role in (fp.ROLE_WEB, fp.ROLE_INGEST, fp.ROLE_WORKER):
        fp.start_fingerprint_publisher(role)

    publisher.assert_not_called()
    assert fp.process_publisher_roles() == frozenset()
    assert shared.calls == [] and shared.values == {}


def test_the_resolver_never_confirms_its_key_against_its_own_publication(
    settings, shared, publisher
):
    settings.ID_TOKEN_SECRET = KEY_A
    fp.start_fingerprint_publisher(fp.ROLE_INGEST)
    fp.publish_once(fp.ROLE_INGEST)
    assert set(shared.values) == {fp.id_signer_fp_key(fp.ROLE_INGEST)}
    assert resolver._parity() == fp.PARITY_ABSENT_PEER
    shared.values[fp.id_signer_fp_key(fp.ROLE_WEB)] = fp.id_signer_fingerprint()
    assert resolver._parity() == fp.PARITY_OK


def test_the_publisher_starts_from_the_entry_points_and_no_app_config():
    asgi = (ROOT / "tfc" / "asgi.py").read_text()
    assert asgi.index("warm_http_urlconf()\n") < asgi.index(
        "start_fingerprint_publisher(ROLE_WEB)"
    )
    worker = (
        ROOT / "tfc" / "management" / "commands" / "start_temporal_worker.py"
    ).read_text()
    handle = worker.index("def handle(")
    call = worker.index("start_fingerprint_publisher(\n", handle)
    assert handle < call
    assert (
        'ROLE_INGEST if "trace_ingestion" in queues_to_poll else ROLE_WORKER'
        in worker[call:]
    )
    app_configs = list(ROOT.glob("*/apps.py"))
    assert app_configs
    for path in app_configs:
        assert "start_fingerprint_publisher" not in path.read_text(), path


def _db_project(organization, workspace, *, name, redaction, trace_type="observe"):
    return Project.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type=trace_type,
        metadata={"pii_redaction_enabled": redaction},
    )


@pytest.mark.django_db
def test_a_null_workspace_project_with_its_flag_on_redacts_and_gets_the_token(
    organization, workspace, engines
):
    name = f"collector-{uuid.uuid4().hex[:8]}"
    null_workspace = _db_project(organization, workspace, name=name, redaction=True)
    Project.with_simulation.filter(pk=null_workspace.pk).update(workspace=None)
    null_workspace.refresh_from_db()
    assert null_workspace.workspace_id is None
    default_workspace = _db_project(organization, workspace, name=name, redaction=False)
    assert pii_redaction_for_project(null_workspace) is True
    assert pii_redaction_for_project(default_workspace) is False
    end_user = derive_collector_end_user(
        {"user.id": EMAIL},
        null_workspace,
        str(organization.id),
        redacting=pii_redaction_for_project(null_workspace),
        scrub_cache={},
    )
    assert end_user.user_id == expected_id_token(null_workspace, EMAIL)
    assert EMAIL not in json.dumps(end_user.__dict__, default=str)


@pytest.mark.django_db
def test_a_project_with_its_flag_off_and_no_sibling_gets_the_raw_id(
    organization, workspace
):
    project = _db_project(
        organization, workspace, name=f"c-{uuid.uuid4().hex[:8]}", redaction=False
    )
    assert pii_redaction_for_project(project) is False
    end_user = derive_collector_end_user(
        {"user.id": "customer-7"}, project, str(organization.id), redacting=False
    )
    assert end_user.user_id == "customer-7"
    assert end_user.end_user_id == deterministic_end_user_id(
        project.id, str(organization.id), "customer-7", None
    )


@pytest.mark.django_db
def test_a_sibling_of_another_type_does_not_turn_redaction_on(organization, workspace):
    name = f"c-{uuid.uuid4().hex[:8]}"
    observe = _db_project(organization, workspace, name=name, redaction=False)
    _db_project(
        organization, workspace, name=name, redaction=True, trace_type="experiment"
    )
    assert pii_redaction_for_project(observe) is False


@pytest.mark.django_db
def test_the_decision_reads_no_cache(organization, workspace, monkeypatch):
    project = _db_project(
        organization, workspace, name=f"c-{uuid.uuid4().hex[:8]}", redaction=True
    )
    stale = mock.Mock()
    stale.get.return_value = False
    monkeypatch.setattr(pii_settings, "cache", stale)
    assert pii_redaction_for_project(project) is True


@pytest.mark.django_db
def test_an_unmatched_project_is_unresolved_without_a_value():
    project = _project()
    project.name = f"project {EMAIL}"
    with pytest.raises(PIISettingUnresolved) as raised:
        pii_redaction_for_project(project)
    assert EMAIL not in str(raised.value) + repr(raised.value)


def test_metadata_that_is_not_a_dict_redacts():
    project = _project()
    project.metadata = ["not", "a", "dict"]
    assert pii_redaction_for_project(project) is True


@pytest.mark.parametrize(
    ("project", "reason"),
    [
        (None, "skipped_project_deleted"),
        (_project(deleted=True), "skipped_project_deleted"),
        (_project(simulation=uuid.uuid4()), "skipped_simulation_project"),
        (_project(trace_type="experiment"), "skipped_not_observe"),
    ],
)
def test_projects_left_null_on_purpose_are_skipped_before_any_read(
    monkeypatch, project, reason
):
    lookup = mock.Mock(side_effect=AssertionError("looked up"))
    monkeypatch.setattr(pii_settings, "pii_redaction_for_project", lookup)
    assert resolver._prepare_project(project, "p", "ok") == (None, "skip", reason)
    lookup.assert_not_called()


def test_an_unresolved_setting_holds_the_project(monkeypatch):
    monkeypatch.setattr(
        pii_settings,
        "pii_redaction_for_project",
        mock.Mock(side_effect=PIISettingUnresolved("project setting not matched")),
    )
    assert resolver._prepare_project(_project(), "p", "ok") == (
        None,
        "held",
        resolver.HELD_SETTING_UNRESOLVED,
    )


@pytest.mark.parametrize(
    "parity",
    [
        "unkeyed",
        "absent",
        "absent_peer",
        "mismatch",
        "unshared",
        "conflict",
        "read_failed",
    ],
)
def test_a_redacting_project_is_held_unless_parity_is_ok(monkeypatch, parity):
    monkeypatch.setattr(pii_settings, "pii_redaction_for_project", lambda p: True)
    monkeypatch.setattr(resolver, "_engines_ready", lambda: True)
    assert resolver._prepare_project(_project(), "p", parity) == (
        None,
        "held",
        f"key_parity_{parity}",
    )
    context, kind, _reason = resolver._prepare_project(_project(), "p", "ok")
    assert kind == "ok" and context.redacting is True


@pytest.mark.parametrize("parity", ["ok", "absent", "absent_peer", "mismatch"])
def test_a_project_that_does_not_redact_now_is_skipped_whatever_the_parity(
    monkeypatch, parity
):
    monkeypatch.setattr(pii_settings, "pii_redaction_for_project", lambda p: False)
    ready = mock.Mock(side_effect=AssertionError("engines checked"))
    monkeypatch.setattr(resolver, "_engines_ready", ready)
    assert resolver._prepare_project(_project(), "p", parity) == (
        None,
        "skip",
        "skipped_not_redacting_now",
    )
    ready.assert_not_called()


def test_the_resolver_refuses_to_derive_without_redaction(engine, fake_ch):
    pctx = resolver._Project(engine, engine.pk, ORG, False)
    fake_ch.answer(resolver._STEP_B_SQL, [_step_b_row(uid_s=EMAIL)])
    with (
        mock.patch.object(otel_span_module, "derive_collector_end_user") as derive,
        pytest.raises(resolver.UnredactedDeriveRefused) as raised,
    ):
        resolver._count_project(_new_run(), pctx, 0, HOUR_US)
    derive.assert_not_called()
    assert EMAIL not in str(raised.value) + repr(raised.value)


def test_without_a_token_secret_a_redacting_project_derives_nothing(settings, engines):
    settings.ID_TOKEN_SECRET = ""
    for attributes in ({"user.id": EMAIL}, {"user.id": f"other.{EMAIL}"}):
        assert (
            derive_collector_end_user(attributes, _project(), ORG, redacting=True)
            is None
        )
    engines.assert_not_called()


def test_no_link_without_a_token_secret_even_if_parity_said_ok(
    engine, settings, fake_ch, engines
):
    settings.ID_TOKEN_SECRET = ""
    fake_ch.answer(resolver._STEP_B_SQL, [_step_b_row(uid_s=EMAIL)])
    result = resolver.resolve_range(project_ids=[engine.pk], gauge=False)
    assert result["projects"][engine.pk] == {"skipped_not_derived": 1}
    assert resolver._END_USER_STATES_SQL not in [s[1] for s in fake_ch.statements]
    engines.assert_not_called()


def _otlp_span(project):
    return {
        "trace_id": uuid.uuid4().hex,
        "span_id": uuid.uuid4().hex,
        "parent_id": None,
        "name": "root",
        "start_time": 1_700_000_000_000_000_000,
        "end_time": 1_700_000_001_000_000_000,
        "attributes": {"fi.span.kind": "CHAIN"},
        "resource": {"attributes": {"service.name": "svc"}},
        "events": [],
        "status": "OK",
        "project_name": project.name,
        "project_type": "observe",
    }


_PARITY_CASES = [
    pytest.param({"user.id": EMAIL}, id="email-type-none"),
    pytest.param({"user.id": f"user:{EMAIL}"}, id="prefixed-email"),
    pytest.param({"user.id": "customer-42"}, id="no-pii"),
    pytest.param({"user.id": 4242}, id="int-id"),
    pytest.param({"user.id": "customer-42", "user.id.type": ""}, id="type-empty"),
    pytest.param({"user.id": EMAIL, "user.id.type": "email"}, id="type-email"),
    pytest.param(
        {"user.id": "customer-42", "user.id.type": "account"}, id="type-other"
    ),
    pytest.param(
        {"user.id": EMAIL, "user.id.hash": f"hash:{EMAIL}"}, id="hash-with-pii"
    ),
    pytest.param(
        {"user.id": "customer-42", "user.metadata": {"contact": EMAIL}},
        id="metadata-with-pii",
    ),
]


@pytest.mark.django_db
@pytest.mark.parametrize("redaction", [True, False])
@pytest.mark.parametrize("attributes", _PARITY_CASES)
def test_derive_gives_the_end_user_otlp_ingestion_gives(
    organization, user, workspace, engines, redaction, attributes
):
    project = _db_project(
        organization, workspace, name=f"c-{uuid.uuid4().hex[:8]}", redaction=redaction
    )
    data = _otlp_span(project)
    data["attributes"].update(attributes)
    with mock.patch.object(
        otel_span_module, "CuratedEndUser", wraps=CuratedEndUser
    ) as curated:
        create_single_otel_span(
            data, str(organization.id), str(user.id), str(workspace.id)
        )
    ingested = curated.call_args.kwargs
    derived = derive_collector_end_user(
        dict(attributes),
        project,
        str(organization.id),
        redacting=pii_redaction_for_project(project),
        scrub_cache={},
    )
    raw = str(attributes["user.id"])
    user_id = (
        raw.replace(EMAIL, expected_id_token(project, EMAIL)) if redaction else raw
    )
    user_id_type = get_user_id_type(attributes.get("user.id.type"))
    expected_id = deterministic_end_user_id(
        project.id, str(organization.id), user_id, user_id_type
    )
    assert derived.end_user_id == ingested["end_user_id"] == expected_id
    assert derived.user_id == ingested["user_id"] == user_id
    assert derived.user_id_type == ingested["user_id_type"]
    assert derived.user_id_hash == ingested["user_id_hash"]
    assert derived.metadata == ingested["metadata"]
    if redaction:
        assert EMAIL not in json.dumps(derived.__dict__, default=str)


def test_derive_returns_nothing_for_a_non_observe_project_or_an_empty_id():
    observe, experiment = _project(), _project(trace_type="experiment")
    with mock.patch.object(pii_scrubber, "_ensure_engines", return_value=False):
        assert (
            derive_collector_end_user({"user.id": "x"}, experiment, ORG, redacting=True)
            is None
        )
    for attrs in ({}, {"user.id": ""}):
        assert derive_collector_end_user(attrs, observe, ORG, redacting=False) is None


@pytest.mark.parametrize("attributes", [{"user.id": EMAIL}, {}])
def test_derive_refuses_without_engines_before_reading_a_value(attributes):
    with (
        mock.patch.object(pii_scrubber, "_ensure_engines", return_value=False),
        mock.patch.object(pii_scrubber, "scrub_pii_in_string") as scrub,
        pytest.raises(PIIScrubError) as raised,
    ):
        derive_collector_end_user(attributes, _project(), ORG, redacting=True)
    scrub.assert_not_called()
    assert EMAIL not in str(raised.value) + repr(raised.value)


def test_a_scrub_failure_is_raised_without_its_value(engines, monkeypatch):
    monkeypatch.setattr(
        otel_span_module,
        "scrub_span_attributes",
        mock.Mock(side_effect=ValueError(f"cannot read {EMAIL}")),
    )
    with pytest.raises(PIIScrubError) as raised:
        derive_collector_end_user({"user.id": EMAIL}, _project(), ORG, redacting=True)
    assert EMAIL not in str(raised.value) + repr(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__ is True


def test_missing_ids_and_literal_string_ids_are_distinct():
    assert resolver._rebuild_attributes(_attribute_row()) == (None, "value_missing")
    for text in ("0", "Inf", "-Inf", "customer-7"):
        row = _attribute_row(uid_has_s=1, uid_s=text)
        assert resolver._rebuild_attributes(row) == ({"user.id": text}, "ok")


def test_langfuse_alias_is_discovered_and_read_in_every_scan():
    for sql in (
        resolver._STEP_A_SQL,
        resolver._DAYS_SQL,
        resolver._STEP_B_SQL,
        resolver._GAUGE_UNITS_SQL,
        resolver._GAUGE_CANDIDATES_SQL,
    ):
        for name in ("user.id", "langfuse.user.id"):
            for tier in ("string", "number", "bool"):
                assert f"mapContains(attrs_{tier}, '{name}')" in sql
            assert f"JSONHas(attributes_extra, '{name}')" in sql
    assert "attrs_string['langfuse.user.id']" in resolver._STEP_B_SQL
    assert "attrs_string['enduser.id']" not in resolver._STEP_B_SQL


@pytest.mark.parametrize("canonical", [None, "customer-7"])
def test_langfuse_alias_falls_back_before_keyed_derivation(engines, canonical):
    project = _project()
    row = _attribute_row(
        uid_has_s=canonical is not None, uid_s=canonical or "", lf_has_s=1, lf_s=EMAIL
    )
    attrs, reason = resolver._rebuild_attributes(row)
    assert reason == "ok"
    assert attrs == {"user.id": canonical or EMAIL}
    derived = derive_collector_end_user(attrs, project, ORG, redacting=True)
    expected = canonical or expected_id_token(project, EMAIL)
    assert derived.user_id == expected
    assert derived.end_user_id == deterministic_end_user_id(
        project.id, ORG, expected, None
    )


@pytest.mark.parametrize("id_type", ["email", "phone", "uuid"])
def test_the_other_end_user_attributes_remain_strings(id_type):
    row = _attribute_row(
        uid_has_s=1,
        uid_s="customer-7",
        typ_has_s=1,
        typ_s=id_type,
        hsh_has_s=1,
        hsh_s="opaque",
        md_has_s=1,
        md_s='{"plan": "pro"}',
    )
    assert resolver._rebuild_attributes(row) == (
        {
            "user.id": "customer-7",
            "user.id.type": id_type,
            "user.id.hash": "opaque",
            "user.metadata": '{"plan": "pro"}',
        },
        "ok",
    )


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"uid_has_b": 1}, "value_non_string_uid"),
        ({"uid_has_s": 0, "uid_has_n": 1}, "value_non_string_uid"),
        ({"uid_has_s": 0, "uid_has_x": 1}, "value_non_string_uid"),
        ({"uid_has_s": 0, "lf_has_x": 1}, "value_non_string_lf"),
        ({"typ_has_b": 1}, "value_non_string_typ"),
        ({"hsh_has_n": 1}, "value_non_string_hsh"),
        ({"md_has_b": 1}, "value_non_string_md"),
        ({"md_has_x": 1}, "value_non_string_md"),
        ({"overflow_valid": 0}, "value_invalid_overflow"),
        ({"uid_s": "", "lf_has_s": 1, "lf_s": EMAIL}, "value_empty"),
        ({"uid_has_s": 0, "lf_has_s": 1, "lf_s": ""}, "value_empty"),
        (
            {"uid_has_s": 0, "uid_has_b": 1, "lf_has_s": 1, "lf_s": EMAIL},
            "value_non_string_uid",
        ),
        (
            {"uid_has_s": 0, "uid_has_n": 1, "lf_has_s": 1, "lf_s": EMAIL},
            "value_non_string_uid",
        ),
        ({"lf_has_n": 1}, "value_non_string_lf"),
        (
            {"uid_has_s": 0, "lf_has_s": 1, "lf_s": EMAIL, "lf_has_b": 1},
            "value_non_string_lf",
        ),
        ({"typ_has_s": 1, "typ_s": "email", "typ_has_n": 1}, "value_non_string_typ"),
        ({"hsh_has_s": 1, "hsh_s": "opaque", "hsh_has_x": 1}, "value_non_string_hsh"),
        ({"md_has_s": 1, "md_s": "{}", "md_has_b": 1}, "value_non_string_md"),
        ({"eu_has_s": 1}, "value_other_id_name"),
        ({"eu_has_n": 1}, "value_other_id_name"),
        ({"eu_has_b": 1}, "value_other_id_name"),
        ({"eu_has_x": 1}, "value_other_id_name"),
        ({"typ_has_s": 1, "typ_s": EMAIL}, "value_unnamed_id_type"),
        ({"typ_has_s": 1, "typ_s": "account"}, "value_unnamed_id_type"),
    ],
)
def test_an_ineligible_tier_never_derives_or_falls_back(
    engine, fake_ch, fields, reason
):
    fake_ch.answer(resolver._STEP_B_SQL, [_step_b_row(**fields)])
    with mock.patch.object(resolver, "_derive") as derive:
        result = resolver.resolve_range(project_ids=[engine.pk], gauge=False)
    assert result["projects"][engine.pk] == {reason: 1}
    assert result["stopped_at"] == []
    derive.assert_not_called()
    assert resolver._END_USER_STATES_SQL not in [s[1] for s in fake_ch.statements]


def test_only_absent_or_live_owned_traces_reach_derivation(engine, fake_ch):
    owned, deleted, foreign, absent = [uuid.uuid4() for _ in range(4)]
    rows = Trace.all_objects.using.return_value.filter.return_value.values_list
    rows.return_value = [
        (owned, engine.id, False),
        (deleted, engine.id, True),
        (foreign, uuid.uuid4(), False),
    ]
    fake_ch.answer(
        resolver._STEP_B_SQL,
        [
            _step_b_row(kh=i, trace_id=str(trace), uid_s=f"user-{i}")
            for i, trace in enumerate((owned, deleted, foreign, absent, "invalid"), 1)
        ],
    )
    with mock.patch.object(resolver, "_derive", wraps=resolver._derive) as derive:
        result = resolver.resolve_range(project_ids=[engine.pk], gauge=False)
    Trace.all_objects.using.assert_called_once_with("default")
    Trace.all_objects.using.return_value.filter.assert_called_once_with(
        id__in={owned, deleted, foreign, absent}
    )
    assert result["projects"][engine.pk] == {
        "skipped_refused_trace": 2,
        "skipped_invalid_trace": 1,
        "would_stamp": 2,
    }
    assert [c.args[1]["user.id"] for c in derive.call_args_list] == ["user-1", "user-4"]


@pytest.fixture
def candidates(engine, fake_ch):
    simulated = str(uuid.uuid4())
    deleted = deterministic_end_user_id(engine.id, ORG, "deleted-user", None)
    fake_ch.answer(resolver._SIM_TRACES_SQL, [(simulated,)])
    fake_ch.answer(resolver._END_USER_STATES_SQL, [(deleted, 1, 0)])
    fake_ch.answer(
        resolver._STEP_B_SQL,
        [
            _step_b_row(kh=1, uid_s=EMAIL),
            _step_b_row(kh=2, uid_has_s=0, lf_has_s=1, lf_s=EMAIL),
            _step_b_row(kh=3, uid_has_b=1),
            _step_b_row(kh=4, uid_s="deleted-user"),
            _step_b_row(kh=5, trace_id=simulated),
            _step_b_row(kh=6, latest_rows=2),
            _step_b_row(kh=7, stamp_ok=0),
        ],
    )
    return {
        "would_stamp": 2,
        "value_non_string_uid": 1,
        "skipped_deleted_end_user": 1,
        "skipped_simulated_trace": 1,
        "skipped_tied_version": 1,
        "skipped_stamp_mismatch": 1,
    }


def _assert_reads_only(fake_ch, engine, output, logs):
    assert fake_ch.commands() == []
    sql_sent = [sql for _kind, sql, _params, _settings in fake_ch.statements]
    assert resolver._STEP_B_SQL in sql_sent
    assert resolver._END_USER_STATES_SQL in sql_sent
    assert resolver._GAUGE_UNITS_SQL in sql_sent
    assert all(sql.lstrip().startswith("SELECT") for sql in sql_sent)
    assert all("INSERT" not in sql.upper() for sql in sql_sent)
    token = expected_id_token(engine, EMAIL)
    derived = str(deterministic_end_user_id(engine.id, ORG, token, None))
    text = json.dumps(
        [fake_ch.statements, output, logs, cache.get_many(STATE_KEYS)], default=str
    )
    for value in (EMAIL, token, derived, "deleted-user"):
        assert value not in text


def test_scheduled_pass_counts_would_link_by_reason_with_zero_writes(
    enabled, engine, fake_ch, candidates
):
    with capture_logs() as logs:
        result = resolve_collector_end_users._original_func()
    assert result["projects"] == {engine.pk: candidates}
    assert {k: result[k] for k in candidates} == candidates
    assert cache.get(resolver.WATERMARK_KEY) == NOW_US
    assert cache.get(resolver.LOCK_KEY) is None
    _assert_reads_only(fake_ch, engine, result, logs)


def test_command_counts_would_link_by_reason_with_zero_writes(
    settings, engine, fake_ch, candidates
):
    settings.TRACER_COLLECTOR_END_USER_RESOLVE_ENABLED = False
    out = io.StringIO()
    with capture_logs() as logs:
        call_command(CMD, stdout=out)
    text = out.getvalue()
    expected = " ".join(f"{name}={n}" for name, n in sorted(candidates.items()))
    assert f"project {engine.pk}: {expected}" in text.splitlines()
    totals = next(line for line in text.splitlines() if line.startswith("totals:"))
    assert set(expected.split()) <= set(totals.split())
    assert "key parity: ok" in text and "Counted only" in text
    assert cache.get_many(STATE_KEYS) == {}
    _assert_reads_only(fake_ch, engine, text, logs)


def test_counts_stay_separate_for_projects_with_different_settings(
    engine, enabled, fake_ch, monkeypatch
):
    off, unresolved = _project(), _project()
    projects = {p.pk: p for p in (engine, off, unresolved)}

    def redacts(project):
        if project is unresolved:
            raise PIISettingUnresolved(EMAIL)
        return project is engine

    monkeypatch.setattr(resolver, "_load_projects", lambda ids: projects)
    monkeypatch.setattr(pii_settings, "pii_redaction_for_project", redacts)
    fake_ch.answer(resolver._STEP_A_SQL, [(pid,) for pid in projects])
    fake_ch.answer(resolver._STEP_B_SQL, [_step_b_row()])
    result = resolver.run_pass()
    assert result["projects"] == {
        engine.pk: {"would_stamp": 1},
        off.pk: {"skipped_not_redacting_now": 1},
        unresolved.pk: {"skipped_setting_unresolved": 1},
    }
    scanned = [
        p["p"] for _, sql, p, _ in fake_ch.statements if sql == resolver._DAYS_SQL
    ]
    assert scanned == [engine.pk]


@pytest.mark.parametrize(
    "reason", ["pii_engines", "key_parity_unkeyed", "key_parity_mismatch"]
)
def test_both_entry_points_report_blockers_before_reading_identities(
    engine, enabled, fake_ch, monkeypatch, reason
):
    if reason == "pii_engines":
        monkeypatch.setattr(resolver, "_engines_ready", lambda: False)
    else:
        parity = reason.removeprefix("key_parity_")
        monkeypatch.setattr(resolver, "_parity", lambda: parity)
    with mock.patch.object(resolver, "_derive") as derive:
        result = resolver.run_pass()
        out = io.StringIO()
        call_command(CMD, "--project", engine.pk, stdout=out)
    derive.assert_not_called()
    assert result["projects"][engine.pk] == {"skipped_" + reason: 1}
    assert f"project {engine.pk}: skipped_{reason}=1" in out.getvalue()
    assert resolver._DAYS_SQL not in [s[1] for s in fake_ch.statements]


def test_the_command_derives_nothing_for_a_project_that_stopped_redacting(
    engine, fake_ch, monkeypatch
):
    monkeypatch.setattr(pii_settings, "pii_redaction_for_project", lambda p: False)
    fake_ch.answer(resolver._GAUGE_UNITS_SQL, [(engine.pk, DAY)])
    fake_ch.answer(resolver._GAUGE_CANDIDATES_SQL, [(3,)])
    out = io.StringIO()
    with mock.patch.object(otel_span_module, "derive_collector_end_user") as derive:
        call_command(
            CMD, "--project", engine.pk, "--since", "2026-01-01T00:00:00", stdout=out
        )
    derive.assert_not_called()
    text = out.getvalue()
    assert "skipped_not_redacting_now=1" in text
    assert "intentional_not_redacting_now=" in text
    assert "would_stamp" not in text
    assert resolver._STEP_B_SQL not in [s[1] for s in fake_ch.statements]
    assert cache.get_many(STATE_KEYS) == {}


def test_the_command_refuses_an_until_later_than_now_minus_the_lag(monkeypatch):
    resolve = mock.Mock()
    monkeypatch.setattr(resolver, "resolve_range", resolve)
    with pytest.raises(CommandError, match="--until must be at most now"):
        call_command(
            CMD, "--until", datetime.now(UTC).isoformat(), stdout=io.StringIO()
        )
    resolve.assert_not_called()


def test_the_command_reports_a_failure_without_a_chained_error(monkeypatch):
    monkeypatch.setattr(
        resolver, "resolve_range", mock.Mock(side_effect=RuntimeError(EMAIL))
    )
    with pytest.raises(CommandError) as raised:
        call_command(CMD, "--project", str(uuid.uuid4()), stdout=io.StringIO())
    assert str(raised.value) == "count failed (RuntimeError)"
    assert raised.value.__cause__ is None and raised.value.__context__ is None


def test_with_the_flag_off_the_activity_touches_nothing(settings, monkeypatch):
    settings.TRACER_COLLECTOR_END_USER_RESOLVE_ENABLED = False
    touched = mock.Mock(side_effect=AssertionError("touched"))
    monkeypatch.setattr(pii_scrubber, "_ensure_engines", touched)
    monkeypatch.setattr(resolver, "_new_client", touched)
    monkeypatch.setattr(resolver, "_load_projects", touched)
    monkeypatch.setattr(resolver, "acquire_lease", touched)
    monkeypatch.setattr(pii_settings, "pii_redaction_for_project", touched)
    assert resolve_collector_end_users._original_func() == {"skipped_flag_off": 1}
    assert resolver.run_pass() == {"skipped_flag_off": 1}
    touched.assert_not_called()


def test_the_activity_reports_a_lost_lease_as_a_count(enabled, monkeypatch):
    monkeypatch.setattr(
        resolver, "run_pass", mock.Mock(side_effect=resolver.LeaseLost("lease_lost"))
    )
    with capture_logs() as logs:
        result = resolve_collector_end_users._original_func()
    assert result == {"lease_lost": 1}
    alarms = [e for e in logs if e["event"] == "collector_end_user_alarm"]
    assert alarms and alarms[0]["lease_lost"] == 1


def test_the_activity_raises_any_other_failure_without_a_value(enabled, monkeypatch):
    monkeypatch.setattr(
        resolver, "run_pass", mock.Mock(side_effect=RuntimeError(f"row {EMAIL}"))
    )
    with pytest.raises(resolver.CollectorEndUserResolveError) as raised:
        resolve_collector_end_users._original_func()
    assert str(raised.value) == "collector_end_user_pass_failed:RuntimeError"
    assert raised.value.__cause__ is None and raised.value.__context__ is None


def test_the_alarm_counters_and_enable_preconditions_are_documented():
    for doc in (resolver.__doc__, activity_module.__doc__):
        for name in (*activity_module.ALARM_COUNTERS, "gauge_blind"):
            assert f"``{name}``" in doc
        assert "off" in doc and "staging" in doc
    assert "paused" in activity_module.__doc__


def test_no_new_module_text_carries_a_schema_change_keyword():
    sources = [
        resolver.__file__,
        activity_module.__file__,
        fp.__file__,
        ROOT / "tracer" / "management" / "commands" / f"{CMD}.py",
    ]
    for source in sources:
        text = Path(source).read_text().upper()
        for keyword in (
            "DELETE FROM",
            "ALTER TABLE",
            "OPTIMIZE TABLE",
            "TRUNCATE TABLE",
            "INSERT INTO",
        ):
            assert keyword not in text, (source, keyword)


def test_the_lease_is_owned_renewed_and_released_by_its_token_on_a_local_cache():
    assert resolver.acquire_lease(resolver.LOCK_KEY, "owner", lease_s=300)
    assert not resolver.acquire_lease(resolver.LOCK_KEY, "other", lease_s=300)
    resolver.renew_lease_or_abort("owner", lease_s=300)
    cache.set(resolver.LOCK_KEY, "new-owner", 300)
    with pytest.raises(resolver.LeaseLost):
        resolver.renew_lease_or_abort("owner", lease_s=300)
    assert not resolver.release_lease(resolver.LOCK_KEY, "owner")
    assert cache.get(resolver.LOCK_KEY) == "new-owner"
    assert not resolver.fenced_state_write("owner", {resolver.WATERMARK_KEY: NOW_US})
    assert cache.get(resolver.WATERMARK_KEY) is None
    assert resolver.fenced_state_write("new-owner", {resolver.WATERMARK_KEY: NOW_US})
    assert cache.get(resolver.WATERMARK_KEY) == NOW_US
    assert resolver.release_lease(resolver.LOCK_KEY, "new-owner")
    assert cache.get(resolver.LOCK_KEY) is None


class _FakeRedis:
    def __init__(self):
        self.store = {}
        self.expiry_ms = {}

    def eval(self, script, numkeys, *args):
        keys, argv = list(args[:numkeys]), list(args[numkeys:])
        owner = self.store.get(keys[0])
        if script is resolver._REDIS_ACQUIRE_SCRIPT:
            if owner is not None:
                return 0
            self.store[keys[0]] = argv[0]
            self.expiry_ms[keys[0]] = int(argv[1])
            return 1
        if owner != argv[0]:
            return 0
        if script is resolver._REDIS_RENEW_SCRIPT:
            self.expiry_ms[keys[0]] = int(argv[1])
        elif script is resolver._REDIS_RELEASE_SCRIPT:
            del self.store[keys[0]]
        elif script is resolver._REDIS_FENCED_WRITE_SCRIPT:
            for key, value in zip(keys[1:], argv[1:], strict=True):
                self.store[key] = value
        else:
            raise AssertionError("unknown script")
        return 1


def test_the_lease_is_atomic_and_token_fenced_on_redis(monkeypatch):
    redis = _FakeRedis()
    adapter = SimpleNamespace(
        get_client=lambda write: redis,
        make_key=lambda key: f":1:{key}",
        encode=lambda value: value if isinstance(value, str) else json.dumps(value),
    )
    monkeypatch.setattr(resolver, "_redis_cache_client", lambda: adapter)
    lock = f":1:{resolver.LOCK_KEY}"
    assert resolver.acquire_lease(resolver.LOCK_KEY, "owner", lease_s=300)
    assert not resolver.acquire_lease(resolver.LOCK_KEY, "other", lease_s=300)
    redis.expiry_ms[lock] = 1
    resolver.renew_lease_or_abort("owner", lease_s=300)
    assert redis.expiry_ms[lock] == 300_000
    assert resolver.fenced_state_write("owner", {resolver.WATERMARK_KEY: NOW_US})
    redis.store[lock] = "new-owner"
    with pytest.raises(resolver.LeaseLost):
        resolver.renew_lease_or_abort("owner", lease_s=300)
    assert not resolver.fenced_state_write("owner", {resolver.WATERMARK_KEY: 0})
    assert redis.store[f":1:{resolver.WATERMARK_KEY}"] == str(NOW_US)
    assert not resolver.release_lease(resolver.LOCK_KEY, "owner")
    assert redis.store[lock] == "new-owner"


def test_a_statement_after_the_lease_was_taken_over_is_never_sent(fake_ch):
    run = _new_run()
    cache.set(resolver.LOCK_KEY, "new-owner", 300)
    with pytest.raises(resolver.LeaseLost):
        run.query(resolver._CH_NOW_SQL)
    assert fake_ch.statements == []


def test_each_statement_ends_inside_the_deadline_and_the_lease(fake_ch):
    _new_run(deadline_s=30).query(resolver._CH_NOW_SQL)
    cache.delete(resolver.LOCK_KEY)
    _new_run(knobs={"LOCK_LEASE_S": 40}).query(resolver._CH_NOW_SQL)
    by_deadline, by_lease = (s[3]["max_execution_time"] for s in fake_ch.statements)
    assert 5 <= by_deadline <= 30 - 10
    assert 5 <= by_lease <= 40 - 15
    assert fake_ch.statements[0][3]["timeout_overflow_mode"] == "throw"
    assert fake_ch.statements[0][3]["read_overflow_mode"] == "throw"


def test_too_little_time_left_sends_nothing(fake_ch):
    with pytest.raises(resolver.DeadlineReached):
        _new_run(deadline_s=12).query(resolver._CH_NOW_SQL)
    assert fake_ch.statements == []


def test_a_lease_takeover_stops_the_pass_before_the_next_query(fake_ch, enabled):
    def takeover(_sql, _params):
        assert resolver.run_pass() == {"skipped_locked": 1}
        cache.set(resolver.LOCK_KEY, "new-owner", 300)
        return [(NOW_US,)]

    fake_ch.answer(resolver._CH_NOW_SQL, takeover)
    assert resolver.run_pass()["lease_lost"] == 1
    assert len(fake_ch.statements) == 1
    assert cache.get_many(STATE_KEYS) == {resolver.LOCK_KEY: "new-owner"}


def test_a_failed_statement_is_raised_without_its_message(fake_ch):
    fake_ch.answer(resolver._CH_NOW_SQL, mock.Mock(side_effect=RuntimeError(EMAIL)))
    with pytest.raises(resolver.StatementFailed) as raised:
        _new_run().query(resolver._CH_NOW_SQL)
    assert EMAIL not in str(raised.value) + repr(raised.value)
    assert raised.value.__cause__ is None and raised.value.__context__ is None


def test_a_failing_discovery_slice_advances_only_to_the_last_complete_slice(
    engine, fake_ch, enabled, settings
):
    settings.TRACER_COLLECTOR_END_USER_OVERLAP_S = 0
    cache.set(resolver.WATERMARK_KEY, NOW_US - 2 * HOUR_US, None)
    fake_ch.answer(
        resolver._STEP_A_SQL,
        mock.Mock(side_effect=[[], RuntimeError(EMAIL), []]),
    )
    with capture_logs() as logs:
        first = resolver.run_pass()
    assert first["step_a_failed"] == 1
    assert EMAIL not in json.dumps(logs, default=str)
    assert cache.get(resolver.WATERMARK_KEY) == NOW_US - HOUR_US
    assert not resolver.run_pass().get("step_a_failed")
    assert cache.get(resolver.WATERMARK_KEY) == NOW_US


def test_step_a_stopped_with_slices_left_is_counted_and_alarmed(fake_ch):
    run = _new_run()
    with capture_logs() as logs:
        found, covered = resolver._step_a(run, 0, HOUR_US, stop_at=0)
    assert not found and covered is None
    assert run.counts["step_a_partial"] == 1
    assert any(log.get("alarm") == "step_a_partial" for log in logs)
    assert not fake_ch.statements


def test_read_failure_keeps_the_watermark_and_does_not_log_values(
    engine, fake_ch, enabled
):
    cache.set(resolver.WATERMARK_KEY, NOW_US - US, None)
    fake_ch.answer(resolver._STEP_B_SQL, mock.Mock(side_effect=RuntimeError(EMAIL)))
    with capture_logs() as logs:
        result = resolver.run_pass()
    assert result["projects"][engine.pk] == {"ch_error": 1}
    assert cache.get(resolver.WATERMARK_KEY) == NOW_US - US
    assert EMAIL not in json.dumps([logs, result], default=str)


def test_paging_counts_each_key_and_never_sends_a_value_in_sql(
    engine, settings, fake_ch
):
    settings.TRACER_COLLECTOR_END_USER_CHUNK_ROWS = 1
    seen = []

    def page(_sql, params):
        seen.append(params["after"])
        if params["after"] >= 2:
            return []
        return [_step_b_row(kh=params["after"] + 1, uid_s=EMAIL)]

    fake_ch.answer(resolver._STEP_B_SQL, page)
    result = resolver.resolve_range(project_ids=[engine.pk])
    assert result["would_stamp"] == 2
    assert seen == [0, 1, 2]
    assert cache.get_many(STATE_KEYS) == {}
    _assert_reads_only(fake_ch, engine, result, [])


def test_gauge_stage_one_takes_the_latest_version_over_every_version_of_a_key():
    for sql in (resolver._GAUGE_CANDIDATES_SQL, resolver._STEP_B_SQL):
        inner_start = sql.index("IN (")
        assert sql.count("created_at >=") == 1
        assert sql.index("created_at >=") > inner_start
        day_scope = "PREWHERE project_id = {p:UUID} AND toDate(start_time) = {day:Date}"
        assert day_scope in sql[:inner_start]
        assert resolver._FRAGMENTS["HAS_LATEST_NULL"] in sql[inner_start:]


@pytest.mark.parametrize(
    ("prepared", "counter"),
    [
        ((None, "skip", "skipped_not_observe"), "intentional_project"),
        (
            (None, "skip", "skipped_not_redacting_now"),
            "intentional_not_redacting_now",
        ),
        ((None, "held", "key_parity_absent"), "held_key_parity_absent"),
    ],
)
def test_projects_left_null_on_purpose_or_held_are_never_a_gap(
    fake_ch, prepared, counter
):
    fake_ch.answer(resolver._GAUGE_CANDIDATES_SQL, [(7,)])
    counts = resolver._gauge_unit(
        _new_run(), resolver._GaugeSweep(), prepared, str(uuid.uuid4()), DAY, 0, 10
    )
    assert counts == {"candidates": 7, counter: 7}
    assert len(fake_ch.statements) == 1


def test_the_gauge_keeps_its_read_cursor_across_sweeps_and_wraps(
    engine, enabled, settings, fake_ch
):
    settings.TRACER_COLLECTOR_END_USER_GAUGE_CLASSIFY_KEYS_PER_PROJECT = 1
    first_lo = NOW_US - resolver._knobs()["GAUGE_DAYS"] * resolver._DAY_US
    fake_ch.answer(resolver._STEP_A_SQL, [])
    fake_ch.answer(
        resolver._GAUGE_UNITS_SQL,
        lambda _s, p: [(engine.pk, DAY)] if p["lo"] == first_lo else [],
    )
    fake_ch.answer(resolver._GAUGE_CANDIDATES_SQL, [(2,)])
    seen = []

    def page(_sql, params):
        seen.append(params["after"])
        return [_step_b_row(kh=params["after"] + 1)] if params["after"] < 2 else []

    fake_ch.answer(resolver._STEP_B_SQL, page)
    for expected in (1, 2, None):
        result = resolver.run_pass()
        assert result.get("gauge_would_stamp", 0) == int(expected is not None)
        assert not result.get("would_stamp")
        state = cache.get(resolver.GAUGE_CURSOR_KEY)
        if expected is None:
            assert engine.pk not in state["cursor"]
        else:
            assert state["cursor"][engine.pk][-1] == expected
        state["last_us"] = 0
        cache.set(resolver.GAUGE_CURSOR_KEY, state, None)
    assert seen == [0, 1, 2]
    assert not fake_ch.commands()


def test_the_sweep_budget_rotates_to_the_project_it_starved(engine, fake_ch):
    fake_ch.answer(resolver._GAUGE_CANDIDATES_SQL, [(10,)])
    run = _new_run(knobs={"GAUGE_CLASSIFY_KEYS_PER_SWEEP": 0})
    early, late = sorted(str(uuid.uuid4()) for _ in range(2))
    sweep = resolver._GaugeSweep()
    prepared = (resolver._Project(engine, late, ORG, True), "ok", "")
    counts = resolver._gauge_unit(run, sweep, prepared, late, DAY, 0, 10)
    resolver._gauge_finish(sweep, {late: counts})
    assert counts["unclassified"] == 10
    assert sweep.rr == late
    units = sorted([(early, DAY), (late, DAY)], key=lambda u: sweep.unit_key(*u))
    assert units[0][0] == late


def test_a_project_that_classified_nothing_raises_gauge_blind(engine, fake_ch):
    run = _new_run(knobs={"GAUGE_CLASSIFY_KEYS_PER_PROJECT": 0, "GAUGE_DAYS": 1})
    fake_ch.answer(resolver._GAUGE_UNITS_SQL, [(engine.pk, DAY)])
    fake_ch.answer(resolver._GAUGE_CANDIDATES_SQL, [(10,)])
    with capture_logs() as logs:
        result = resolver._gauge(run, NOW_US - HOUR_US, "ok", resolver._GaugeSweep())
    assert result["projects"][engine.pk]["unclassified_stalled"] == 1
    assert any(e.get("alarm") == "gauge_blind" for e in logs)


@pytest.mark.parametrize("overflow_at", ["count", "first_page", "later_page"])
def test_recurring_gauge_overflow_shares_one_ordered_budget_across_halves(
    engine, fake_ch, monkeypatch, overflow_at
):
    halves = {(0, 5): [1, 2, 101], (5, 10): [100, 102]}
    classified = []

    def candidates(_sql, p):
        if (p["lo"], p["hi"]) == (0, 10):
            if overflow_at == "count":
                raise RuntimeError("Code: 307")
            return [(5,)]
        return [(len(halves[p["lo"], p["hi"]]),)]

    def page(_sql, p):
        bounds = (p["lo"], p["hi"])
        if bounds == (0, 10):
            if overflow_at == "first_page" or p["after"]:
                raise RuntimeError("Code: 307")
            return [_step_b_row(kh=1)]
        rest = [kh for kh in halves[bounds] if kh > p["after"]]
        return [_step_b_row(kh=kh) for kh in rest[: p["limit"]]]

    def classify(_run, _pctx, keys, _simulated, _tally, *, gauge):
        assert gauge
        classified.extend(k["kh"] for k in keys)

    fake_ch.answer(resolver._GAUGE_CANDIDATES_SQL, candidates)
    fake_ch.answer(resolver._STEP_B_SQL, page)
    monkeypatch.setattr(resolver, "_classify_page", classify)
    budget = 2 if overflow_at == "later_page" else 1
    run = _new_run(
        knobs={
            "GAUGE_CLASSIFY_KEYS_PER_PROJECT": budget,
            "GAUGE_CLASSIFY_KEYS_PER_SWEEP": budget,
            "CHUNK_ROWS": 1,
        }
    )
    pid = engine.pk
    prepared = resolver._prepare_project(engine, pid, "ok")
    cursor = {}
    for _ in range(6):
        sweep = resolver._GaugeSweep(cursor=cursor)
        before = len(classified)
        counts = resolver._gauge_unit(run, sweep, prepared, pid, DAY, 0, 10)
        resolver._gauge_finish(sweep, {pid: counts})
        assert len(classified) - before == sweep.total_classified <= budget
        cursor = sweep.cursor
        if not cursor:
            break
    assert not cursor
    first_attempt = [1] if overflow_at == "later_page" else []
    assert classified == first_attempt + [1, 2, 100, 101, 102]


def test_an_overflowing_gauge_slice_is_split_once_then_counted_truncated(
    engine, fake_ch
):
    run = _new_run()
    prepared = resolver._prepare_project(engine, engine.pk, "ok")
    overflow = RuntimeError("Code: 307. DB::Exception: too many bytes")
    for replies, expected in (
        ([overflow, [(0,)], [(0,)]], Counter()),
        ([overflow, overflow], Counter(gauge_truncated=1)),
    ):
        answer = mock.Mock(side_effect=replies)
        fake_ch.answer(resolver._GAUGE_CANDIDATES_SQL, answer)
        counts = resolver._gauge_unit(
            run, resolver._GaugeSweep(), prepared, engine.pk, DAY, 0, 10
        )
        assert counts == expected
        assert answer.call_count == len(replies)
