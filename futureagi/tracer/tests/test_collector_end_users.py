"""Users-view parity for collector spans: the resolver, without a database
server for ClickHouse.

ClickHouse is a fake that answers the resolver's statements by their SQL text
and records every statement, including any it was not told about, which each
test asserts did not happen (the resolver turns a failing statement into a
count, so an unanswered one must not pass for a clean run). The live
statement shapes are pinned in ``test_collector_end_users_clickhouse.py``.
"""

import io
import json
import re
import threading
import time
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils.crypto import salted_hmac
from structlog.testing import capture_logs

from model_hub.models.ai_model import AIModel
from tracer.management.commands.resolve_collector_end_users import Command
from tracer.models.project import Project
from tracer.services.clickhouse.v2 import collector_end_users as resolver
from tracer.services.clickhouse.v2 import curated_writer
from tracer.services.clickhouse.v2.curated_writer import CuratedEndUser
from tracer.services.clickhouse.v2.deterministic_id import deterministic_end_user_id
from tracer.tasks import collector_end_users as activity_module
from tracer.tasks.collector_end_users import resolve_collector_end_users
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
NOW_NS = NOW_US * 1_000
DAY = date(2026, 11, 20)
COLUMNS = ["project_id", "trace_id", "id", "end_user_id", "_version"]
STATE_KEYS = (
    resolver.LOCK_KEY,
    resolver.WATERMARK_KEY,
    resolver.PENDING_KEY,
    resolver.RR_CURSOR_KEY,
    resolver.GAUGE_LAST_KEY,
    resolver.GAUGE_CURSOR_KEY,
    resolver.GAUGE_PARTIAL_KEY,
)
ALARM_WORDS = (
    "gap",
    "gauge_blind",
    "held",
    "pending_expired",
    "pending_stalled",
    "lease_lost",
    "pending_full",
    "state_write_failed",
    "step_a_failed",
    "replica_sync_failed",
)
_EMAIL_PATTERN = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


# --- Fakes and fixtures ---------------------------------------------------------


class _FakeClient:
    """Answers statements by SQL text. ``answers`` holds ``(match, response)``
    pairs; a response is rows, a callable of ``(sql, parameters)``, or raises
    from that callable. Unanswered SQL is recorded in ``unknown``, and the
    external data each statement sent in ``externals`` as ``(sql, data)``."""

    def __init__(self):
        self.answers = []
        self.statements = []
        self.unknown = []
        self.externals = []

    def answer(self, sql, response):
        self.answers.append((lambda text, _p: text == sql, response))

    def _respond(self, sql, parameters):
        for match, response in self.answers:
            if match(sql, parameters):
                return response(sql, parameters) if callable(response) else response
        self.unknown.append(sql)
        return []

    def query(self, sql, parameters=None, settings=None, external_data=None):
        parameters = dict(parameters or {})
        self.statements.append(("query", sql, parameters, dict(settings or {})))
        self.externals.append((sql, external_data))
        return SimpleNamespace(result_rows=list(self._respond(sql, parameters)))

    def command(self, sql, parameters=None, settings=None, external_data=None):
        parameters = dict(parameters or {})
        self.statements.append(("command", sql, parameters, dict(settings or {})))
        self.externals.append((sql, external_data))
        return self._respond(sql, parameters)

    def sent_tables(self):
        """Every external table sent (with ``external_rows`` in use), by name:
        ``{name: [rows, ...]}``, one list entry per statement."""
        sent = {}
        for _sql, data in self.externals:
            for name, _structure, rows in getattr(data, "tables", ()):
                sent.setdefault(name, []).append(rows)
        return sent

    def close(self):
        return None

    def commands(self):
        return [sql for kind, sql, _p, _s in self.statements if kind == "command"]


def _fails(message):
    def respond(_sql, _parameters):
        raise RuntimeError(message)

    return respond


@pytest.fixture(autouse=True)
def _clean_resolver_state():
    cache.delete_many(list(STATE_KEYS))
    yield
    cache.delete_many(list(STATE_KEYS))


@pytest.fixture
def fake_ch(monkeypatch):
    client = _FakeClient()
    monkeypatch.setattr(resolver, "_get_restamp_client", lambda: client)
    monkeypatch.setattr(resolver, "_new_restamp_client", lambda session_id=None: client)
    monkeypatch.setattr(resolver, "_reset_restamp_client", lambda: None)
    return client


@pytest.fixture
def external_rows(monkeypatch):
    """External data as the tables it holds, ``(name, structure, rows)``, so
    a test can read what each statement sent. Both modules that build it are
    patched; an empty table is left out, as the real builder does."""

    def tables(specs):
        kept = [(name, structure, list(rows)) for name, structure, rows in specs]
        kept = [table for table in kept if table[2]]
        return SimpleNamespace(tables=kept) if kept else None

    monkeypatch.setattr(resolver, "external_tables", tables)
    monkeypatch.setattr(curated_writer, "external_tables", tables)


@pytest.fixture
def enabled(settings, monkeypatch):
    """The flag on, and the session graph's sum metrics taken as moved off
    the per-session rollup (the interlock is tested on its own)."""
    settings.TRACER_COLLECTOR_END_USER_RESOLVE_ENABLED = True
    monkeypatch.setattr(resolver, "rollup_sum_guard_ok", lambda: True)


def _prepare(now_us=NOW_US):
    def prepare(run):
        run.ch_now_us = now_us
        run.columns = list(COLUMNS)

    return prepare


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
    now = time.monotonic()
    return resolver._Run(
        token=token,
        knobs=values,
        deadline=now + deadline_s,
        lease_expiry=now + values["LOCK_LEASE_S"],
    )


def _step_b_row(**values):
    row = {
        "observation_type": "llm",
        "service_name": "svc",
        "trace_id": "trace-1",
        "id": "span-1",
        "kh": 7,
        "k_start_us": NOW_US - HOUR_US,
        "arrived_us": NOW_US - HOUR_US,
        "read_version": 5_000,
        "stamp_ok": 1,
        "est_len": 10,
        "session_id": None,
        "cost": 0.0,
        "total_tokens": 0,
    }
    for name in resolver._ATTRIBUTE_FIELDS:
        row[name] = 0.0 if name == "uid_n" else ("" if "has" not in name else 0)
    row.update({"uid_has_s": 1, "uid_s": "customer-7"})
    row.update(values)
    return tuple(row[name] for name in resolver._STEP_B_FIELDS)


def _scrub(text, *, strict=False):
    """Stands in for Presidio: each email becomes its token."""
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


def _id_token(project, value):
    """The keyed token of *value* in an id of *project*'s spans, worked out
    independently of the code under test."""
    salt = f"{ID_TOKEN_PURPOSE}:{project.pk}"
    digest = salted_hmac(salt, value.encode(), algorithm="sha256").hexdigest()
    return f"<EMAIL_ADDRESS:{digest[:12]}>"


# --- Key parity: the id-signer fingerprint ---------------------------------------


class _SharedCache:
    """A cache every process shares; django-redis exposes a client."""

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


class _LocalCache:
    """A local memory cache: no client."""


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
    settings.SECRET_KEY = secret
    fp.publish_once(role)


def _fingerprint(settings, secret):
    settings.SECRET_KEY = secret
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
    """A region with no Python ingestion at all: the web process and the
    tasks_l worker publish, and the worker confirms against the web key."""
    _publish(settings, KEY_A, fp.ROLE_WEB)
    _publish(settings, KEY_A, fp.ROLE_WORKER)

    assert fp.id_signer_parity(own_roles={fp.ROLE_WORKER}) == fp.PARITY_OK
    assert fp.id_signer_parity(own_roles=()) == fp.PARITY_OK


@pytest.mark.parametrize("role", [fp.ROLE_WORKER, fp.ROLE_INGEST, fp.ROLE_WEB])
def test_a_process_never_confirms_its_key_against_its_own_publication(
    settings, shared, role
):
    """Only the resolver's own process published: absent_peer, so redacting
    projects are held. An ingest-role worker that polls every queue alone is
    the same case."""
    _publish(settings, KEY_A, role)
    _publish(settings, KEY_A, fp.ROLE_WORKER)

    assert fp.id_signer_parity(own_roles={role}) == fp.PARITY_ABSENT_PEER


def test_a_split_cache_leaves_the_resolver_without_a_peer(settings, monkeypatch):
    web_cache, worker_cache = _SharedCache(), _SharedCache()
    monkeypatch.setattr(fp, "cache", web_cache)
    _publish(settings, KEY_A, fp.ROLE_WEB)
    monkeypatch.setattr(fp, "cache", worker_cache)
    _publish(settings, KEY_A, fp.ROLE_WORKER)

    assert fp.id_signer_parity(own_roles={fp.ROLE_WORKER}) == fp.PARITY_ABSENT_PEER


@pytest.mark.parametrize(("first", "second"), [(KEY_A, KEY_B), (KEY_B, KEY_A)])
def test_two_keys_conflict_whichever_publishes_first(settings, shared, first, second):
    _publish(settings, first, fp.ROLE_WEB)
    _publish(settings, second, fp.ROLE_INGEST)

    settings.SECRET_KEY = KEY_A
    assert fp.id_signer_parity(own_roles={fp.ROLE_WORKER}) == fp.PARITY_CONFLICT
    assert shared.timeouts[fp.ID_SIGNER_FP_CONFLICT_KEY] == fp.FP_TTL_SECONDS


def test_every_key_expires_and_parity_recovers_once_the_old_key_is_gone(
    settings, shared
):
    """Both the role keys and the conflict key are written with a 1800 s
    expiry. Once the disagreeing publisher stops, they expire (here: cleared,
    as the cache would after 1800 s), and the matching publishers' next turn
    gives ok again; nothing is cleaned up by hand."""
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


def test_parity_reasons_for_a_missing_or_different_key(settings, shared):
    settings.SECRET_KEY = KEY_A
    assert fp.id_signer_parity(own_roles=()) == fp.PARITY_ABSENT

    shared.values[fp.id_signer_fp_key(fp.ROLE_WEB)] = _fingerprint(settings, KEY_B)
    settings.SECRET_KEY = KEY_A
    assert fp.id_signer_parity(own_roles=()) == fp.PARITY_MISMATCH


def test_a_local_cache_is_unshared_and_an_unreadable_one_is_read_failed(
    settings, monkeypatch
):
    monkeypatch.setattr(fp, "cache", _LocalCache())
    assert fp.id_signer_parity(own_roles=()) == fp.PARITY_UNSHARED

    monkeypatch.setattr(fp, "cache", _BrokenCache())
    fingerprint = _fingerprint(settings, KEY_A)
    with capture_logs() as logs:
        assert fp.id_signer_parity(own_roles=()) == fp.PARITY_READ_FAILED
        fp.publish_once(fp.ROLE_WEB)

    assert logs
    assert fingerprint not in json.dumps(logs, default=str)
    assert {entry["error_type"] for entry in logs} == {"ConnectionError"}


def test_the_publisher_starts_one_daemon_thread_and_no_cache_call_inline(
    monkeypatch, shared
):
    started = []

    class _Thread:
        def __init__(self, *, target, name, daemon):
            self.daemon = daemon
            started.append(self)

        def start(self):
            return None

    wake = threading.Event()
    monkeypatch.setattr(fp, "threading", SimpleNamespace(Thread=_Thread))
    monkeypatch.setattr(fp, "_publisher", None)
    monkeypatch.setattr(fp, "_process_roles", set())
    monkeypatch.setattr(fp, "_wake", wake)

    fp.start_fingerprint_publisher(fp.ROLE_WEB)
    fp.start_fingerprint_publisher(fp.ROLE_WEB)
    assert not wake.is_set()
    fp.start_fingerprint_publisher(fp.ROLE_INGEST)
    fp.start_fingerprint_publisher("not-a-role")

    assert len(started) == 1
    assert started[0].daemon is True
    assert fp.process_publisher_roles() == {fp.ROLE_WEB, fp.ROLE_INGEST}
    assert wake.is_set()
    assert shared.calls == []


def test_the_resolver_never_confirms_its_key_against_its_own_publication(
    settings, shared, monkeypatch
):
    """The production path, with no roles passed: ``_parity`` reads the roles
    this process publishes under. A worker that polls the ingestion queue as
    well as tasks_l publishes as ingest, and that publication alone is never
    ok; another process's web key with the same fingerprint is."""

    class _Thread:
        def __init__(self, *, target, name, daemon):
            self.daemon = daemon

        def start(self):
            return None

    monkeypatch.setattr(fp, "threading", SimpleNamespace(Thread=_Thread))
    monkeypatch.setattr(fp, "_publisher", None)
    monkeypatch.setattr(fp, "_process_roles", set())
    monkeypatch.setattr(fp, "_wake", threading.Event())
    settings.SECRET_KEY = KEY_A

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


# --- The redaction decision (fails closed) ---------------------------------------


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
    """A same-name project in the default workspace with its flag off does
    not turn the NULL-workspace project's redaction off, and the end user it
    derives holds the token, never the raw value."""
    name = f"collector-{uuid.uuid4().hex[:8]}"
    # Saving fills a missing workspace from the request context, so the
    # project is moved out of its workspace with a queryset update.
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
    assert end_user.user_id == _id_token(null_workspace, EMAIL)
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
    """The (name, trace type) rule plus the project's own flag, as the OTLP
    paths decide; the collector's name-wide rule is not ORed in."""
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


@pytest.mark.parametrize("parity", ["absent", "absent_peer", "mismatch", "unshared"])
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
    """The collector leaves a row NULL only where it saw the project as
    redacting or could not tell, so nothing is derived for a project whose
    redaction is off now; the engines are not even checked."""
    monkeypatch.setattr(pii_settings, "pii_redaction_for_project", lambda p: False)
    ready = mock.Mock(side_effect=AssertionError("engines checked"))
    monkeypatch.setattr(resolver, "_engines_ready", ready)

    assert resolver._prepare_project(_project(), "p", parity) == (
        None,
        "skip",
        resolver.SKIPPED_NOT_REDACTING_NOW,
    )
    assert resolver.SKIPPED_NOT_REDACTING_NOW == "skipped_not_redacting_now"
    ready.assert_not_called()


def test_the_resolver_refuses_to_derive_without_redaction(monkeypatch):
    """Defence in depth: a context without redaction never reaches the
    derivation, and the refusal carries no value."""
    derive = mock.Mock(side_effect=AssertionError("derived"))
    monkeypatch.setattr(otel_span_module, "derive_collector_end_user", derive)
    pid = str(uuid.uuid4())
    pctx = resolver._Project(
        project=_project(pid), project_id=pid, org=ORG, redacting=False
    )

    with pytest.raises(resolver.UnredactedDeriveRefused) as raised:
        resolver._derive(pctx, {"user.id": EMAIL})

    derive.assert_not_called()
    assert pctx.derive_cache == {}
    assert EMAIL not in str(raised.value) + repr(raised.value)
    assert resolver._failure_code(raised.value) == "unredacted_derive_refused"


def test_a_refused_derivation_leaves_the_scan_before_anything_is_written(
    fake_ch, monkeypatch
):
    """The refusal is not turned into a pending reason: it leaves the
    project's scan, and so the pass, before any end user or span version is
    written."""
    derive = mock.Mock(side_effect=AssertionError("derived"))
    monkeypatch.setattr(otel_span_module, "derive_collector_end_user", derive)
    fake_ch.answer(resolver._DAYS_SQL, [(DAY,)])
    fake_ch.answer(resolver._SIM_TRACES_SQL, [])
    fake_ch.answer(resolver._STEP_B_SQL, [_step_b_row(uid_s=EMAIL)])
    run = _new_run()
    pid = str(uuid.uuid4())
    pctx = resolver._Project(
        project=_project(pid), project_id=pid, org=ORG, redacting=False
    )

    with pytest.raises(resolver.UnredactedDeriveRefused):
        resolver._resolve_project(run, pctx, 0, HOUR_US, mode="apply", row_budget=10)

    derive.assert_not_called()
    assert fake_ch.commands() == []
    assert run.ledger == []
    assert run.counts.get("ch_error", 0) == 0
    assert fake_ch.unknown == []


# --- Derivation: parity with ingestion ---------------------------------------------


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
    """The OTLP path's end user is captured where it is built; the
    derivation runs after the capture, so it is never compared with itself.
    The expected id is also worked out independently."""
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
    user_id = raw.replace(EMAIL, _id_token(project, EMAIL)) if redaction else raw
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

    def derive(attributes, project, redacting):
        return derive_collector_end_user(attributes, project, ORG, redacting=redacting)

    # Not an observe project: nothing is derived, not even an engine check.
    with mock.patch.object(pii_scrubber, "_ensure_engines", return_value=False):
        assert derive({"user.id": "x"}, experiment, True) is None
    assert derive({"user.id": ""}, observe, False) is None
    assert derive({}, observe, False) is None


@pytest.mark.parametrize("attributes", [{"user.id": EMAIL}, {}])
def test_derive_refuses_without_engines_before_reading_a_value(attributes):
    with (
        mock.patch.object(pii_scrubber, "_ensure_engines", return_value=False),
        mock.patch.object(pii_scrubber, "scrub_pii_in_string") as scrub,
    ):
        with pytest.raises(PIIScrubError) as raised:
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
    # Raised with ``from None`` inside the handler: no cause, and the context
    # is suppressed from every rendering.
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__ is True


def test_engines_down_holds_a_redacting_project(monkeypatch):
    monkeypatch.setattr(pii_settings, "pii_redaction_for_project", lambda p: True)
    monkeypatch.setattr(resolver, "_engines_ready", lambda: False)

    assert resolver._prepare_project(_project(), "p", "ok") == (
        None,
        "held",
        resolver.HELD_PII_ENGINES,
    )


def test_a_count_selecting_a_redacting_project_needs_the_engines(fake_ch, monkeypatch):
    project = _project()
    monkeypatch.setattr(resolver, "_prepare_run", _prepare())
    monkeypatch.setattr(resolver, "_load_projects", lambda ids: {project.pk: project})
    monkeypatch.setattr(resolver, "_parity", lambda: "ok")
    monkeypatch.setattr(pii_settings, "pii_redaction_for_project", lambda p: True)
    monkeypatch.setattr(pii_scrubber, "_ensure_engines", lambda: False)

    with pytest.raises(resolver.CollectorEndUserResolveError) as raised:
        resolver.resolve_range(project_ids=[project.pk], gauge=False)

    assert str(raised.value) == "pii_engines_unavailable"
    assert fake_ch.statements == []
    assert cache.get(resolver.LOCK_KEY) is None


@pytest.mark.parametrize("apply", [False, True])
def test_the_command_refuses_without_engines_in_every_resolve_mode(
    settings, monkeypatch, apply
):
    settings.TRACER_COLLECTOR_END_USER_RESOLVE_ENABLED = True
    monkeypatch.setattr(Command, "_any_redacts", lambda self, ids: True)
    monkeypatch.setattr(pii_scrubber, "_ensure_engines", lambda: False)
    resolve = mock.Mock()
    monkeypatch.setattr(resolver, "resolve_range", resolve)
    args = ["--project", str(uuid.uuid4())] + (["--apply"] if apply else [])

    with pytest.raises(CommandError, match="PII engines unavailable"):
        call_command(CMD, *args, stdout=io.StringIO())

    resolve.assert_not_called()
    assert cache.get(resolver.LOCK_KEY) is None


# --- Value rebuild ------------------------------------------------------------------


def _attribute_row(**values):
    row = {name: "" for name in resolver._ATTRIBUTE_FIELDS}
    for name in resolver._ATTRIBUTE_FIELDS:
        if "_has_" in name:
            row[name] = 0
    row["uid_n"] = 0.0
    row.update(values)
    return row


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ({"uid_has_s": 1, "uid_s": "customer-7"}, ("customer-7", "ok")),
        ({"uid_has_n": 1, "uid_n": 123.0}, ("123", "ok")),
        ({"uid_x": "12345678901234567890123"}, ("12345678901234567890123", "ok")),
        ({"uid_x": '"customer-7"'}, ("customer-7", "ok")),
        ({"uid_has_n": 1, "uid_n": 1.5}, (None, "value_unparseable")),
        ({"uid_has_n": 1, "uid_n": float(2**60)}, (None, "value_unparseable")),
        ({"uid_x": "true"}, (None, "value_unsupported")),
        ({"uid_x": '{"a": 1}'}, (None, "value_unsupported")),
        ({"uid_x": "[1, 2]"}, (None, "value_unsupported")),
        ({"uid_x": '{"a": '}, (None, "value_unparseable")),
        ({"uid_has_s": 1, "uid_s": ""}, (None, "value_empty")),
        ({"uid_has_n": 1, "uid_n": 0.0}, (None, "value_empty")),
        ({"uid_x": "0"}, (None, "value_empty")),
        ({}, (None, "value_missing")),
    ],
)
def test_the_user_id_is_rebuilt_as_the_otlp_paths_read_it(values, expected):
    assert resolver._rebuild_user_id(_attribute_row(**values)) == expected


def test_the_other_end_user_attributes_are_rebuilt_with_their_types():
    row = _attribute_row(
        uid_has_s=1,
        uid_s="customer-7",
        typ_has_s=1,
        typ_s="email",
        md_x='{"plan": "pro"}',
    )

    assert resolver._rebuild_attributes(row) == (
        {
            "user.id": "customer-7",
            "user.id.type": "email",
            "user.metadata": {"plan": "pro"},
        },
        "ok",
    )
    broken = dict(row, md_x='{"plan": ')
    assert resolver._rebuild_attributes(broken) == (None, "value_unparseable")


# --- The lease ---------------------------------------------------------------------


def test_the_lease_is_owned_renewed_and_released_by_its_token_on_a_local_cache():
    assert resolver.acquire_lease(resolver.LOCK_KEY, "owner", lease_s=300)
    assert not resolver.acquire_lease(resolver.LOCK_KEY, "other", lease_s=300)
    resolver.renew_lease_or_abort("owner", lease_s=300)

    cache.set(resolver.LOCK_KEY, "new-owner", 300)
    with pytest.raises(resolver.LeaseLost):
        resolver.renew_lease_or_abort("owner", lease_s=300)
    assert resolver.release_lease(resolver.LOCK_KEY, "owner") is False
    assert cache.get(resolver.LOCK_KEY) == "new-owner"
    assert not resolver.fenced_state_write("owner", {resolver.WATERMARK_KEY: NOW_US})
    assert cache.get(resolver.WATERMARK_KEY) is None

    assert resolver.fenced_state_write("new-owner", {resolver.WATERMARK_KEY: NOW_US})
    assert cache.get(resolver.WATERMARK_KEY) == NOW_US
    assert resolver.release_lease(resolver.LOCK_KEY, "new-owner") is True
    assert cache.get(resolver.LOCK_KEY) is None


class _FakeRedis:
    """Runs the resolver's four Lua scripts by identity, as Redis would."""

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


class _FakeRedisAdapter:
    def __init__(self, raw):
        self.raw = raw

    def get_client(self, write=True):
        return self.raw

    def make_key(self, key):
        return f":1:{key}"

    def encode(self, value):
        return value if isinstance(value, str) else json.dumps(value)


def test_the_lease_is_atomic_and_token_fenced_on_redis(monkeypatch):
    redis = _FakeRedis()
    monkeypatch.setattr(
        resolver, "_redis_cache_client", lambda: _FakeRedisAdapter(redis)
    )
    lock = f":1:{resolver.LOCK_KEY}"

    assert resolver.acquire_lease(resolver.LOCK_KEY, "owner", lease_s=300)
    assert not resolver.acquire_lease(resolver.LOCK_KEY, "other", lease_s=300)
    redis.expiry_ms[lock] = 1
    resolver.renew_lease_or_abort("owner", lease_s=300)
    # A renewal extends the lease to a full lease from now.
    assert redis.expiry_ms[lock] == 300_000
    assert resolver.fenced_state_write("owner", {resolver.WATERMARK_KEY: NOW_US})

    redis.store[lock] = "new-owner"
    with pytest.raises(resolver.LeaseLost):
        resolver.renew_lease_or_abort("owner", lease_s=300)
    assert not resolver.fenced_state_write("owner", {resolver.PENDING_KEY: {}})
    assert f":1:{resolver.PENDING_KEY}" not in redis.store
    assert resolver.release_lease(resolver.LOCK_KEY, "owner") is False
    assert redis.store[lock] == "new-owner"


def test_a_statement_after_the_lease_was_taken_over_is_never_sent(fake_ch):
    run = _new_run()
    cache.set(resolver.LOCK_KEY, "new-owner", 300)

    with pytest.raises(resolver.LeaseLost):
        run.query(resolver._CH_NOW_SQL)

    assert fake_ch.statements == []


def test_each_statement_ends_inside_the_deadline_and_the_lease(fake_ch):
    fake_ch.answer(resolver._CH_NOW_SQL, [(NOW_US,)])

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


def _replicated_run(fake_ch, settings, sync_response):
    settings.TRACER_COLLECTOR_END_USER_REPLICATED_WRITE = "on"
    fake_ch.answer(resolver._CH_NOW_SQL, [(NOW_US,)])
    fake_ch.answer(resolver._PHYSICAL_COLUMNS_SQL, [(name,) for name in COLUMNS])
    fake_ch.answer(resolver._SYNC_REPLICA_SQL, sync_response)
    return _new_run(knobs={"WRITE_MAX_BYTES_TO_READ": 3 * 1024**3})


def test_a_replicated_run_syncs_its_replica_and_only_its_writes_use_a_quorum(
    fake_ch, settings
):
    """Reads never ask for sequential consistency, which would hide rows other
    writers insert without a quorum; the replica is synced before the first
    read instead, and only this module's inserts wait for a quorum."""
    run = _replicated_run(fake_ch, settings, None)
    fake_ch.answer(resolver._STEP_A_SQL, [])
    fake_ch.answer(resolver._RETIRE_SQL, None)

    resolver._prepare_run(run)
    run.query(resolver._STEP_A_SQL, {"lo": 0, "hi": 1})
    run.command(resolver._RETIRE_SQL, {"p": str(uuid.uuid4())})

    sqls = [sql for _kind, sql, _p, _s in fake_ch.statements]
    assert sqls == [
        resolver._CH_NOW_SQL,
        resolver._PHYSICAL_COLUMNS_SQL,
        resolver._SYNC_REPLICA_SQL,
        resolver._STEP_A_SQL,
        resolver._RETIRE_SQL,
    ]
    assert "SYNC REPLICA spans LIGHTWEIGHT" in resolver._SYNC_REPLICA_SQL
    sync, read, write = (entry[3] for entry in fake_ch.statements[2:])
    assert sync["receive_timeout"] == sync["max_execution_time"]
    for values in (sync, read, write):
        assert "select_sequential_consistency" not in values
    assert "insert_quorum" not in read
    assert write["insert_quorum"] == "auto"
    assert write["insert_quorum_parallel"] == 0
    # A write reads under its own byte limit, not the gauge's.
    assert write["max_bytes_to_read"] == 3 * 1024**3
    assert read["max_bytes_to_read"] == run.knobs["GAUGE_MAX_BYTES_TO_READ"]
    assert fake_ch.unknown == []


def test_a_failed_replica_sync_stops_the_run_with_an_alarm(fake_ch, settings):
    run = _replicated_run(
        fake_ch, settings, _fails("Code: 999. DB::Exception: no grant")
    )

    with capture_logs() as logs, pytest.raises(resolver.StatementFailed):
        resolver._prepare_run(run)

    assert [sql for _kind, sql, _p, _s in fake_ch.statements] == [
        resolver._CH_NOW_SQL,
        resolver._PHYSICAL_COLUMNS_SQL,
        resolver._SYNC_REPLICA_SQL,
    ]
    assert run.counts["replica_sync_failed"] == 1
    assert any(e.get("alarm") == "replica_sync_failed" for e in logs)
    # The session was replaced, so the next statement syncs it first.
    fake_ch.answer(resolver._STEP_A_SQL, [])
    with pytest.raises(resolver.StatementFailed):
        run.query(resolver._STEP_A_SQL, {"lo": 0, "hi": 1})
    assert resolver._STEP_A_SQL not in [sql for _k, sql, _p, _s in fake_ch.statements]


def test_the_lease_is_renewed_before_every_statement_and_a_pass_meanwhile_skips(
    fake_ch, enabled, monkeypatch
):
    events = []
    renew = resolver.renew_lease_or_abort

    def renew_and_record(*args, **kwargs):
        events.append("renew")
        return renew(*args, **kwargs)

    def answer(_sql, _parameters):
        events.append("statement")
        assert resolver.run_pass() == {"skipped_locked": 1}
        return [(NOW_US,)]

    monkeypatch.setattr(resolver, "renew_lease_or_abort", renew_and_record)
    fake_ch.answer(resolver._CH_NOW_SQL, answer)
    run = _new_run()

    for _ in range(4):
        run.query(resolver._CH_NOW_SQL)

    assert events == ["renew", "statement"] * 4


def test_a_failed_statement_is_raised_without_its_message(fake_ch):
    fake_ch.answer(
        resolver._CH_NOW_SQL, _fails(f"Code: 241. DB::Exception: row {EMAIL}")
    )

    with pytest.raises(resolver.StatementFailed) as raised:
        _new_run().query(resolver._CH_NOW_SQL)

    assert raised.value.code == 241 and raised.value.overflow
    assert raised.value.error_type == "RuntimeError"
    assert EMAIL not in str(raised.value) + repr(raised.value)
    assert raised.value.__cause__ is None and raised.value.__context__ is None


def test_an_end_users_write_failure_is_raised_without_its_message():
    client = mock.Mock()
    client.command.side_effect = RuntimeError(f"bad row {EMAIL}")
    end_user = CuratedEndUser(
        project_id=uuid.UUID(int=1),
        end_user_id=uuid.UUID(int=2),
        organization_id=ORG,
        user_id=EMAIL,
    )

    with pytest.raises(curated_writer.CuratedWriteError) as raised:
        curated_writer.insert_curated_end_users(
            [(end_user, NOW_US)], client=client, project_id=str(uuid.UUID(int=1))
        )

    assert EMAIL not in str(raised.value) + repr(raised.value)
    assert raised.value.__cause__ is None and raised.value.__context__ is None


# --- Flag off, the rollup interlock and the activity --------------------------------


def test_with_the_flag_off_the_activity_touches_nothing(settings, monkeypatch):
    settings.TRACER_COLLECTOR_END_USER_RESOLVE_ENABLED = False
    touched = mock.Mock(side_effect=AssertionError("touched"))
    monkeypatch.setattr(pii_scrubber, "_ensure_engines", touched)
    monkeypatch.setattr(resolver, "_get_restamp_client", touched)
    monkeypatch.setattr(resolver, "_new_restamp_client", touched)
    monkeypatch.setattr(resolver, "_load_projects", touched)
    monkeypatch.setattr(resolver, "acquire_lease", touched)
    monkeypatch.setattr(pii_settings, "pii_redaction_for_project", touched)

    assert resolve_collector_end_users._original_func() == {"skipped_flag_off": 1}
    assert resolver.run_pass() == {"skipped_flag_off": 1}
    touched.assert_not_called()


def test_the_resolver_refuses_while_the_session_graph_reads_rollup_sums(
    settings, monkeypatch
):
    from tracer.services.clickhouse import session_graph

    settings.TRACER_COLLECTOR_END_USER_RESOLVE_ENABLED = True
    acquire = mock.Mock(side_effect=AssertionError("lease taken"))
    monkeypatch.setattr(resolver, "acquire_lease", acquire)
    monkeypatch.setattr(
        session_graph, "_SESSION_ROLLUP_METRICS", frozenset({"traffic", "cost"})
    )

    assert resolver.rollup_sum_guard_ok() is False
    assert resolver.run_pass() == {"rollup_sum_guard": 1}
    with pytest.raises(resolver.CollectorEndUserResolveError, match="rollup_sum"):
        resolver.resolve_range(project_ids=[str(uuid.uuid4())], apply=True)
    acquire.assert_not_called()

    monkeypatch.setattr(
        session_graph,
        "_SESSION_ROLLUP_METRICS",
        frozenset({"traffic", "session_count", "error_rate", "avg_duration"}),
    )
    assert resolver.rollup_sum_guard_ok() is True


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
    """The alert rules are an enable precondition: both the resolver and the
    activity name every alarm, and the flag ships off."""
    assert activity_module.ALARM_COUNTERS == (
        "pending_expired",
        "pending_stalled",
        "lease_lost",
        "pending_full",
        "state_write_failed",
        "step_a_failed",
        "replica_sync_failed",
    )
    for doc in (resolver.__doc__, activity_module.__doc__):
        for word in ALARM_WORDS:
            assert f"``{word}``" in doc, word
        # The gauge_blind rule keys on what the resolver alarms on; the
        # converging unclassified figure is named as no alarm.
        assert "``unclassified_stalled``" in doc
        assert "``unclassified`` is" in doc and "not an alarm" in doc
    assert "off" in resolver.__doc__ and "staging" in resolver.__doc__
    assert "paused" in activity_module.__doc__


def test_no_new_module_text_carries_a_schema_change_keyword():
    sources = [
        resolver.__file__,
        activity_module.__file__,
        curated_writer.__file__,
        fp.__file__,
        ROOT / "tracer" / "management" / "commands" / f"{CMD}.py",
    ]
    for source in sources:
        text = Path(source).read_text()
        for keyword in (
            "DELETE FROM",
            "ALTER TABLE",
            "OPTIMIZE TABLE",
            "TRUNCATE TABLE",
        ):
            assert keyword not in text, (source, keyword)


# --- The scheduled pass: watermark, pending map, round robin ----------------------


class _PassEnv:
    def __init__(self):
        self.now_us = NOW_US
        self.parity = "ok"
        self.projects = {}
        self.redacting = {}
        self.discovered = []
        self.failing = set()
        self.resolved = []
        self.starts = []
        self.outcomes = {}

    def step_a(self, _sql, parameters):
        if parameters["lo"] in self.failing:
            raise RuntimeError("Code: 307. DB::Exception: read limit")
        return [(pid,) for pid in self.discovered]

    def add(self, pid, *, redacting=True):
        self.projects[pid] = _project(pid)
        self.redacting[pid] = redacting


@pytest.fixture
def pass_env(settings, monkeypatch, enabled, fake_ch):
    settings.TRACER_COLLECTOR_END_USER_LAG_S = 0
    settings.TRACER_COLLECTOR_END_USER_OVERLAP_S = 0
    settings.TRACER_COLLECTOR_END_USER_SLICE_S = 3_600
    env = _PassEnv()

    def prepare(run):
        run.ch_now_us = env.now_us
        run.columns = list(COLUMNS)

    def redacts(project):
        value = env.redacting.get(str(project.pk), True)
        if isinstance(value, BaseException):
            raise value
        return value

    def resolve(run, pctx, floor_us, ceiling_us, *, mode, row_budget, start=None):
        env.resolved.append((pctx.project_id, floor_us, ceiling_us, row_budget))
        env.starts.append(start)
        outcome = env.outcomes.get(pctx.project_id, (True, ceiling_us, ""))
        if isinstance(outcome, BaseException):
            raise outcome
        # An outcome without a position stopped at the start of its slice.
        return outcome if len(outcome) == 4 else (*outcome, None)

    monkeypatch.setattr(resolver, "_prepare_run", prepare)
    monkeypatch.setattr(resolver, "_parity", lambda: env.parity)
    monkeypatch.setattr(
        resolver,
        "_load_projects",
        lambda ids: {pid: env.projects[pid] for pid in ids if pid in env.projects},
    )
    monkeypatch.setattr(resolver, "_engines_ready", lambda: True)
    monkeypatch.setattr(resolver, "_maybe_gauge", lambda *args: None)
    monkeypatch.setattr(resolver, "_resolve_project", resolve)
    monkeypatch.setattr(pii_settings, "pii_redaction_for_project", redacts)
    fake_ch.answer(resolver._STEP_A_SQL, env.step_a)
    yield env
    assert fake_ch.unknown == []


def _share():
    knobs = resolver._knobs()
    per_pass = knobs["PASS_ROWS"] // knobs["PROJECT_SHARE_DIVISOR"]
    return max(knobs["CHUNK_ROWS"], per_pass)


def test_a_failing_project_discovery_slice_holds_the_watermark_and_converges(
    pass_env,
):
    """Step A runs per slice. A slice that fails (here: over its read limit)
    counts step_a_failed, raises the alarm and leaves the watermark at the end
    of the last slice that completed; the next pass carries on from there."""
    cache.set(resolver.WATERMARK_KEY, NOW_US - 3 * HOUR_US, None)
    pass_env.failing = {NOW_US - 2 * HOUR_US}

    with capture_logs() as logs:
        first = resolve_collector_end_users._original_func()

    assert first["step_a_failed"] == 1
    assert cache.get(resolver.WATERMARK_KEY) == NOW_US - 2 * HOUR_US
    alarm_events = [e for e in logs if e["event"] == "collector_end_user_alarm"]
    assert any(e.get("alarm") == "step_a_failed" for e in alarm_events)
    assert any(e.get("step_a_failed") == 1 for e in alarm_events)

    pass_env.failing = set()
    second = resolver.run_pass()

    assert second.get("step_a_failed", 0) == 0
    assert cache.get(resolver.WATERMARK_KEY) == NOW_US


@pytest.mark.parametrize(
    ("stopped_by", "deadline_s", "stop_at"),
    [("pass_share", 200.0, 0.0), ("deadline", 12.0, None)],
)
def test_step_a_stopped_with_slices_left_is_counted_and_alarmed(
    fake_ch, stopped_by, deadline_s, stop_at
):
    """At its share of the pass, or with too little time left for a slice,
    Step A stops; it counts step_a_partial and logs it on the alarm event at
    warning level, with the range left and what stopped it."""
    fake_ch.answer(resolver._STEP_A_SQL, [])
    run = _new_run(deadline_s=deadline_s, knobs={"SLICE_S": 3_600})
    floor = NOW_US - 3 * HOUR_US

    with capture_logs() as logs:
        found, covered = resolver._step_a(run, floor, NOW_US, stop_at=stop_at)

    assert (found, covered) == (set(), None)
    assert run.counts["step_a_partial"] == 1
    [alarm] = [e for e in logs if e.get("alarm") == "step_a_partial"]
    assert alarm["event"] == "collector_end_user_alarm"
    assert alarm["log_level"] == "warning"
    assert (alarm["left_lo_us"], alarm["left_hi_us"]) == (floor, NOW_US)
    assert alarm["stopped_by"] == stopped_by
    assert fake_ch.statements == []


@pytest.mark.parametrize("slice_s", [300, 600])
def test_a_step_a_slice_no_longer_than_the_overlap_is_refused(slice_s):
    """A pass that completes one slice must move the watermark forward:
    with SLICE_S at or below OVERLAP_S, the next floor would never rise."""
    from tfc.settings.runtime_setting_specs import (
        RUNTIME_NUMERIC_SETTING_SPECS,
        load_numeric_settings,
        validate_runtime_numeric_settings,
    )

    values = load_numeric_settings(RUNTIME_NUMERIC_SETTING_SPECS, source={})
    values["TRACER_COLLECTOR_END_USER_OVERLAP_S"] = 600
    values["TRACER_COLLECTOR_END_USER_SLICE_S"] = slice_s

    with pytest.raises(ValueError, match="slice must be longer than the overlap"):
        validate_runtime_numeric_settings(values)

    values["TRACER_COLLECTOR_END_USER_SLICE_S"] = 601
    validate_runtime_numeric_settings(values)


def test_a_project_held_for_key_parity_is_not_scanned_until_parity_is_ok(
    pass_env, fake_ch
):
    pid = str(uuid.uuid4())
    pass_env.add(pid, redacting=True)
    pass_env.parity = "absent_peer"
    floor, since = NOW_US - 5 * HOUR_US, NOW_US - 2 * HOUR_US
    cache.set(resolver.WATERMARK_KEY, NOW_US - HOUR_US, None)
    cache.set(
        resolver.PENDING_KEY, {pid: [floor, "key_parity_absent_peer", since]}, None
    )

    held = resolver.run_pass()

    assert pass_env.resolved == []
    assert held["skipped_key_parity_absent_peer"] == 1
    assert held["held_over_1h"] == 1
    assert cache.get(resolver.PENDING_KEY)[pid] == [
        floor,
        "key_parity_absent_peer",
        since,
        None,
    ]
    assert {sql for _k, sql, _p, _s in fake_ch.statements} == {resolver._STEP_A_SQL}

    pass_env.parity = "ok"
    resolver.run_pass()

    assert pass_env.resolved == [(pid, floor, NOW_US, _share())]
    assert pid not in cache.get(resolver.PENDING_KEY)


def test_a_project_skipped_for_its_setting_is_scanned_from_its_floor_later(
    pass_env,
):
    pid = str(uuid.uuid4())
    pass_env.add(pid)
    pass_env.redacting[pid] = PIISettingUnresolved("project setting lookup failed")
    pass_env.discovered = [pid]
    cache.set(resolver.WATERMARK_KEY, NOW_US - HOUR_US, None)

    first = resolver.run_pass()

    assert first["skipped_setting_unresolved"] == 1
    assert cache.get(resolver.PENDING_KEY)[pid][:2] == [
        NOW_US - HOUR_US,
        "setting_unresolved",
    ]

    pass_env.discovered = []
    pass_env.redacting[pid] = True
    pass_env.now_us = NOW_US + 2 * HOUR_US
    resolver.run_pass()

    assert pass_env.resolved == [
        (pid, NOW_US - HOUR_US, NOW_US + 2 * HOUR_US, _share())
    ]
    assert cache.get(resolver.PENDING_KEY) == {}


def test_a_project_that_stops_redacting_before_the_pass_gets_nothing_derived(
    pass_env, fake_ch
):
    """Its rows arrived while it redacted, so the collector left them with no
    end user, and they wait in the pending map (here: held for key parity).
    Redaction is then turned off. The next pass derives nothing for them: no
    end_users row and no span version is written, the project is counted
    under its own reason, and its pending entry is dropped rather than kept
    for days."""
    pid = str(uuid.uuid4())
    pass_env.add(pid, redacting=True)
    pass_env.parity = "absent_peer"
    floor, since = NOW_US - 5 * HOUR_US, NOW_US - 2 * HOUR_US
    cache.set(resolver.WATERMARK_KEY, NOW_US - HOUR_US, None)
    cache.set(
        resolver.PENDING_KEY, {pid: [floor, "key_parity_absent_peer", since]}, None
    )
    resolver.run_pass()
    assert cache.get(resolver.PENDING_KEY)[pid][1] == "key_parity_absent_peer"

    pass_env.redacting[pid] = False
    pass_env.parity = "ok"
    result = resolver.run_pass()

    assert pass_env.resolved == []
    assert result["skipped_not_redacting_now"] == 1
    assert result.get("held_over_1h", 0) == 0
    assert pid not in cache.get(resolver.PENDING_KEY)
    assert {sql for _k, sql, _p, _s in fake_ch.statements} == {resolver._STEP_A_SQL}
    assert fake_ch.commands() == []
    assert cache.get(resolver.WATERMARK_KEY) == NOW_US


def test_a_floor_past_the_pending_reach_is_clamped_with_an_alarm(pass_env):
    pid = str(uuid.uuid4())
    pass_env.add(pid)
    reach = resolver._knobs()["PENDING_MAX_BACKFILL_S"] * US
    cache.set(resolver.WATERMARK_KEY, NOW_US, None)
    cache.set(
        resolver.PENDING_KEY, {pid: [NOW_US - reach - HOUR_US, "ch_error", 0]}, None
    )

    with capture_logs() as logs:
        result = resolver.run_pass()

    assert result["pending_expired"] == 1
    assert pass_env.resolved == [(pid, NOW_US - reach, NOW_US, _share())]
    assert any(e.get("alarm") == "pending_expired" for e in logs)


def test_a_full_pending_map_keeps_the_watermark(pass_env, settings):
    settings.TRACER_COLLECTOR_END_USER_PENDING_MAX_PROJECTS = 3
    pass_env.parity = "absent"
    pending = {}
    for offset in range(4):
        pid = str(uuid.uuid4())
        pass_env.add(pid, redacting=True)
        pending[pid] = [NOW_US - (offset + 1) * HOUR_US, "key_parity_absent", NOW_US]
    cache.set(resolver.WATERMARK_KEY, NOW_US - HOUR_US, None)
    cache.set(resolver.PENDING_KEY, pending, None)

    result = resolver.run_pass()

    assert result["pending_full"] == 1
    assert cache.get(resolver.WATERMARK_KEY) == NOW_US - HOUR_US
    kept = cache.get(resolver.PENDING_KEY)
    assert len(kept) == 3
    newest = max(pending, key=lambda pid: pending[pid][0])
    assert newest not in kept


def test_projects_take_turns_and_one_over_its_share_does_not_starve_the_rest(
    pass_env,
):
    first, second, third = sorted(str(uuid.uuid4()) for _ in range(3))
    for pid in (first, second, third):
        pass_env.add(pid)
    pass_env.discovered = [first, second, third]
    pass_env.outcomes[second] = (False, NOW_US - HOUR_US, resolver.DEFERRED_SHARE)
    cache.set(resolver.WATERMARK_KEY, NOW_US - HOUR_US, None)
    cache.set(resolver.RR_CURSOR_KEY, first, None)

    result = resolver.run_pass()

    assert [entry[0] for entry in pass_env.resolved] == [second, third, first]
    assert {entry[3] for entry in pass_env.resolved} == {_share()}
    assert result["share_reached"] == 1
    assert cache.get(resolver.RR_CURSOR_KEY) == first
    assert cache.get(resolver.PENDING_KEY)[second][1] == "share_reached"
    assert cache.get(resolver.WATERMARK_KEY) == NOW_US
    assert resolver._rotate([first, second, third], second) == [third, first, second]


def test_a_pass_cut_off_by_its_deadline_defers_the_rest_and_moves_on(pass_env):
    first, second, third = sorted(str(uuid.uuid4()) for _ in range(3))
    for pid in (first, second, third):
        pass_env.add(pid)
    pass_env.discovered = [first, second, third]
    pass_env.outcomes[first] = (False, NOW_US - HOUR_US, resolver.DEFERRED_DEADLINE)
    cache.set(resolver.WATERMARK_KEY, NOW_US - HOUR_US, None)

    resolver.run_pass()

    assert [entry[0] for entry in pass_env.resolved] == [first]
    pending = cache.get(resolver.PENDING_KEY)
    assert pending[second][:2] == [NOW_US - HOUR_US, "deadline"]
    assert pending[third][:2] == [NOW_US - HOUR_US, "deadline"]
    assert cache.get(resolver.WATERMARK_KEY) == NOW_US


def test_a_lost_lease_writes_no_state(pass_env):
    pid = str(uuid.uuid4())
    pass_env.add(pid)
    pass_env.discovered = [pid]
    pass_env.outcomes[pid] = resolver.LeaseLost("lease_lost")
    cache.set(resolver.WATERMARK_KEY, NOW_US - HOUR_US, None)

    result = resolver.run_pass()

    assert result["lease_lost"] == 1
    assert cache.get(resolver.WATERMARK_KEY) == NOW_US - HOUR_US
    assert cache.get(resolver.PENDING_KEY) is None
    assert cache.get(resolver.LOCK_KEY) is None


def test_a_project_cut_off_inside_a_slice_resumes_from_its_position(pass_env):
    """The pending entry keeps the day and key hash the slice got to, and the
    project's next turn starts there; a position stored for another floor is
    not used."""
    pid = str(uuid.uuid4())
    pass_env.add(pid)
    pass_env.discovered = [pid]
    floor = NOW_US - HOUR_US
    cache.set(resolver.WATERMARK_KEY, floor, None)
    position = [DAY.isoformat(), 42]
    pass_env.outcomes[pid] = (False, floor, resolver.DEFERRED_SHARE, position)

    resolver.run_pass()

    assert cache.get(resolver.PENDING_KEY)[pid] == [
        floor,
        "share_reached",
        NOW_US,
        position,
    ]

    pass_env.outcomes.pop(pid)
    resolver.run_pass()

    assert pass_env.starts == [None, position]
    assert pid not in cache.get(resolver.PENDING_KEY)

    # The main window now starts below the stored floor, so the project is
    # scanned from there and the stored position names another slice.
    cache.set(resolver.WATERMARK_KEY, NOW_US - 2 * HOUR_US, None)
    cache.set(resolver.PENDING_KEY, {pid: [floor, "deadline", NOW_US, position]}, None)
    resolver.run_pass()
    assert pass_env.resolved[-1][1] == NOW_US - 2 * HOUR_US
    assert pass_env.starts[-1] is None


def test_a_deferred_project_that_stops_moving_raises_pending_stalled(pass_env):
    """An entry whose floor and position have not moved for an hour is an
    alarm, whatever deferred it; one that moved is not, and its time is
    reset."""
    stuck, moving = sorted(str(uuid.uuid4()) for _ in range(2))
    for pid in (stuck, moving):
        pass_env.add(pid)
    floor, since = NOW_US - 3 * HOUR_US, NOW_US - 2 * HOUR_US
    position = [DAY.isoformat(), 42]
    cache.set(resolver.WATERMARK_KEY, NOW_US - HOUR_US, None)
    cache.set(
        resolver.PENDING_KEY,
        {
            stuck: [floor, "ch_error", since, position],
            moving: [floor, "deadline", since, position],
        },
        None,
    )
    pass_env.outcomes[stuck] = (False, floor, resolver.DEFERRED_CH_ERROR, position)
    pass_env.outcomes[moving] = (
        False,
        floor,
        resolver.DEFERRED_SHARE,
        [DAY.isoformat(), 99],
    )

    with capture_logs() as logs:
        result = resolve_collector_end_users._original_func()

    assert result["pending_stalled"] == 1
    stalled = [e for e in logs if e.get("alarm") == "pending_stalled"]
    assert [e["project_id"] for e in stalled] == [stuck]
    assert any(e.get("pending_stalled") == 1 for e in logs)
    pending = cache.get(resolver.PENDING_KEY)
    assert pending[stuck][2] == since
    assert pending[moving][2] == NOW_US


# --- Command engine: counting and writing, with the fake ---------------------------


@pytest.fixture
def engine(settings, monkeypatch, fake_ch, engines):
    """A redacting project (the resolver resolves no other), key parity ok,
    and the PII engines stood in for."""
    settings.TRACER_COLLECTOR_END_USER_LAG_S = 0
    project = _project()
    monkeypatch.setattr(resolver, "_prepare_run", _prepare())
    monkeypatch.setattr(resolver, "_load_projects", lambda ids: {project.pk: project})
    monkeypatch.setattr(resolver, "_parity", lambda: "ok")
    monkeypatch.setattr(pii_settings, "pii_redaction_for_project", lambda p: True)
    fake_ch.answer(resolver._DAYS_SQL, [(DAY,)])
    fake_ch.answer(resolver._SIM_TRACES_SQL, [])
    fake_ch.answer(resolver._END_USER_STATES_SQL, [])
    yield project
    assert fake_ch.unknown == []


def test_a_count_issues_only_reads_with_no_value_in_their_text_and_no_state(
    engine, fake_ch
):
    fake_ch.answer(resolver._STEP_B_SQL, [_step_b_row(uid_s="customer-sentinel")])

    result = resolver.resolve_range(
        project_ids=[engine.pk],
        since_us=NOW_US - HOUR_US,
        until_us=NOW_US,
        gauge=False,
        sleep_between_chunks=0,
    )

    assert result["would_stamp"] == 1
    assert result.get("ch_error", 0) == 0
    assert result["stopped_at"] == []
    assert fake_ch.commands() == []
    derived = str(deterministic_end_user_id(engine.id, ORG, "customer-sentinel", None))
    for _kind, sql, parameters, _settings in fake_ch.statements:
        assert sql.lstrip().startswith("SELECT")
        text = sql + json.dumps(parameters, default=str)
        assert "customer-sentinel" not in text and derived not in text
    assert cache.get_many(list(STATE_KEYS[1:])) == {}
    assert cache.get(resolver.LOCK_KEY) is None


def test_an_apply_writes_end_users_first_and_logs_the_ledger_before_sending(
    engine, fake_ch, enabled
):
    base = (NOW_NS // 1_000) * 1_000 + resolver.RESTAMP_VERSION_RESIDUE_NS
    # The collector's clock ran ahead of the server's: the copied version is
    # above the statement's base, so the greatest() branch decides.
    read_version = base + 10_000_000
    fake_ch.answer(resolver._STEP_B_SQL, [_step_b_row(read_version=read_version)])
    fake_ch.answer(resolver._CH_NOW_NS_SQL, [(NOW_NS,)])
    fake_ch.answer(
        curated_writer._INSERT_RESOLVED_END_USERS_SQL,
        SimpleNamespace(written_rows=1),
    )
    sent_after = []
    captured = {"logs": []}

    def restamp(_sql, _parameters):
        sent_after.append(
            [
                e.get("phase")
                for e in captured["logs"]
                if e["event"] == "collector_end_user_restamp_ledger"
            ]
        )

    fake_ch.answer(resolver._restamp_sql(COLUMNS), restamp)
    written = read_version + 1_000
    fake_ch.answer(
        resolver._written_sql(keys_table="_restamp", stamped=True),
        [(1, written, written)],
    )

    with capture_logs() as logs:
        captured["logs"] = logs
        result = resolver.resolve_range(
            project_ids=[engine.pk],
            since_us=NOW_US - HOUR_US,
            until_us=NOW_US,
            apply=True,
            sleep_between_chunks=0,
        )

    commands = fake_ch.commands()
    assert commands == [
        curated_writer._INSERT_RESOLVED_END_USERS_SQL,
        resolver._restamp_sql(COLUMNS),
    ]
    assert sent_after == [["attempted"]]
    attempted = next(e for e in logs if e.get("phase") == "attempted")
    assert attempted["version_min"] == base
    assert attempted["version_max"] >= read_version + 1
    assert attempted["version_max"] % 1_000 == resolver.RESTAMP_VERSION_RESIDUE_NS
    assert result["restamped"] == 1
    assert result.get("skipped_superseded", 0) == 0
    assert result["ledger"][0]["version_max"] == written
    assert result["stopped_at"] == []


def test_a_redacting_project_writes_the_token_and_sends_no_raw_value(
    engine, fake_ch, enabled, engines, external_rows, monkeypatch
):
    """From Step B through the end_users insert and the restamp: the
    end_users row holds the keyed token, the span gets the id derived from
    it, and the raw email is in no statement's text, parameters or external
    table."""
    monkeypatch.setattr(resolver, "_parity", lambda: "ok")
    monkeypatch.setattr(pii_settings, "pii_redaction_for_project", lambda p: True)
    fake_ch.answer(resolver._STEP_B_SQL, [_step_b_row(uid_s=EMAIL)])
    fake_ch.answer(resolver._CH_NOW_NS_SQL, [(NOW_NS,)])
    fake_ch.answer(
        curated_writer._INSERT_RESOLVED_END_USERS_SQL,
        SimpleNamespace(written_rows=1),
    )
    fake_ch.answer(resolver._restamp_sql(COLUMNS), None)
    fake_ch.answer(
        resolver._written_sql(keys_table="_restamp", stamped=True),
        [(1, NOW_NS + 617, NOW_NS + 617)],
    )

    result = resolver.resolve_range(
        project_ids=[engine.pk],
        since_us=NOW_US - HOUR_US,
        until_us=NOW_US,
        apply=True,
        sleep_between_chunks=0,
    )

    token = _id_token(engine, EMAIL)
    derived = str(deterministic_end_user_id(engine.id, ORG, token, None))
    assert result["restamped"] == 1
    sent = fake_ch.sent_tables()
    [end_user_rows] = sent["_eu_rows"]
    assert [row["user_id"] for row in end_user_rows] == [token]
    assert [row["end_user_id"] for row in end_user_rows] == [derived]
    # Sent with the restamp and with the read-back of what it wrote.
    for restamp_rows in sent["_restamp"]:
        assert [row["end_user_id"] for row in restamp_rows] == [derived]
    assert sent["_restamp"]
    for _kind, sql, parameters, _settings in fake_ch.statements:
        assert EMAIL not in sql + json.dumps(parameters, default=str)
    assert EMAIL not in json.dumps(sent, default=str)


def test_a_slice_resumes_from_its_position_even_after_a_failure(fake_ch, monkeypatch):
    """A stored position skips the days before it and starts its day after
    the key hash; a scan that stops, or raises, reports how far it got."""
    earlier = date(2026, 11, 19)
    fake_ch.answer(resolver._DAYS_SQL, [(earlier,), (DAY,)])
    calls = []
    outcome = {"raise": False}

    def scan(_run, pctx, day, lo, hi, *, mode, tally, row_budget, after, progress):
        calls.append((day, after))
        progress[1] = after + 5
        if outcome["raise"]:
            raise resolver.StatementFailed("RuntimeError")
        return resolver._DayScan(
            finished=False, reason=resolver.DEFERRED_SHARE, done_kh=after + 5
        )

    monkeypatch.setattr(resolver, "_scan_day", scan)
    run = _new_run()
    pid = str(uuid.uuid4())
    pctx = resolver._Project(
        project=_project(pid), project_id=pid, org=ORG, redacting=True
    )
    start = [DAY.isoformat(), 42]

    def resolve():
        return resolver._resolve_project(
            run, pctx, 0, HOUR_US, mode="apply", row_budget=10, start=start
        )

    assert resolve() == (False, 0, "share_reached", [DAY.isoformat(), 47])
    outcome["raise"] = True
    assert resolve() == (False, 0, "ch_error", [DAY.isoformat(), 47])
    assert calls == [(DAY, 42), (DAY, 42)]
    assert fake_ch.unknown == []


def test_a_day_scan_reports_only_the_keys_it_sent_as_done(
    fake_ch, monkeypatch, engines
):
    """When the share stops a page part-way, the position is the last key
    sent, not the last key read; a failed write leaves it at the page
    before."""
    fake_ch.answer(resolver._SIM_TRACES_SQL, [])
    fake_ch.answer(resolver._END_USER_STATES_SQL, [])
    pages = (
        [_step_b_row(id="a", kh=10), _step_b_row(id="b", kh=20)],
        [_step_b_row(id="c", kh=30), _step_b_row(id="d", kh=40)],
    )
    fake_ch.answer(
        resolver._STEP_B_SQL, lambda _s, p: pages[0] if p["after"] < 20 else pages[1]
    )
    writes = []

    def write(_run, pctx, day, ready, tally, budget):
        outcome = writes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(resolver, "_write_page", write)
    run = _new_run(knobs={"CHUNK_ROWS": 2})
    pid = str(uuid.uuid4())
    pctx = resolver._Project(
        project=_project(pid), project_id=pid, org=ORG, redacting=True
    )

    def scan(progress):
        return resolver._scan_day(
            run,
            pctx,
            DAY,
            0,
            HOUR_US,
            mode="apply",
            tally=lambda *_args, **_kwargs: None,
            row_budget=100,
            progress=progress,
        )

    writes[:] = [(2, "", 20), (1, resolver.DEFERRED_SHARE, 30)]
    progress = [DAY.isoformat(), 0]
    stopped = scan(progress)
    assert (stopped.finished, stopped.reason, stopped.done_kh) == (
        False,
        "share_reached",
        30,
    )
    assert progress == [DAY.isoformat(), 30]

    writes[:] = [(2, "", 20), resolver.StatementFailed("RuntimeError")]
    progress = [DAY.isoformat(), 0]
    with pytest.raises(resolver.StatementFailed):
        scan(progress)
    assert progress == [DAY.isoformat(), 20]
    assert fake_ch.unknown == []


def test_the_command_counts_only_unless_told_to_apply(monkeypatch):
    monkeypatch.setattr(Command, "_any_redacts", lambda self, ids: False)
    resolve = mock.Mock(return_value={"would_stamp": 3, "pass_id": "ab12"})
    monkeypatch.setattr(resolver, "resolve_range", resolve)
    out = io.StringIO()
    pid = str(uuid.uuid4())

    call_command(CMD, "--project", pid, stdout=out)

    kwargs = resolve.call_args.kwargs
    assert kwargs["apply"] is False
    assert kwargs["project_ids"] == [pid]
    assert kwargs["lease_token"]
    assert "would_stamp=3" in out.getvalue()
    assert "Counted only" in out.getvalue()
    assert cache.get(resolver.LOCK_KEY) is None


@pytest.mark.parametrize(
    ("args", "flag", "message"),
    [
        (["--project", "{pid}", "--apply"], False, "--apply is refused"),
        (["--all-projects", "--apply"], False, "--apply is refused"),
        (["--apply"], True, "--apply needs --project or --all-projects"),
        (["--retire-end-users"], True, "--retire-end-users needs --revert"),
        (["--revert", "--version-min", "1"], True, "--version-min and --version-max"),
    ],
)
def test_the_command_refuses_before_it_touches_the_resolver(
    settings, monkeypatch, args, flag, message
):
    settings.TRACER_COLLECTOR_END_USER_RESOLVE_ENABLED = flag
    acquire = mock.Mock(side_effect=AssertionError("lease taken"))
    monkeypatch.setattr(resolver, "acquire_lease", acquire)
    args = [arg.format(pid=uuid.uuid4()) for arg in args]

    with pytest.raises(CommandError, match=re.escape(message)):
        call_command(CMD, *args, stdout=io.StringIO())

    acquire.assert_not_called()


def test_the_command_refuses_an_until_later_than_now_minus_the_lag(monkeypatch):
    acquire = mock.Mock(side_effect=AssertionError("lease taken"))
    monkeypatch.setattr(resolver, "acquire_lease", acquire)

    with pytest.raises(CommandError, match="--until must be at most now"):
        call_command(
            CMD, "--until", datetime.now(UTC).isoformat(), stdout=io.StringIO()
        )

    acquire.assert_not_called()


def test_the_command_refuses_while_another_owner_holds_the_lease(monkeypatch):
    cache.set(resolver.LOCK_KEY, "scheduled-pass", 300)
    resolve = mock.Mock()
    monkeypatch.setattr(resolver, "resolve_range", resolve)

    with pytest.raises(CommandError, match="another resolve pass is running"):
        call_command(CMD, "--project", str(uuid.uuid4()), stdout=io.StringIO())

    resolve.assert_not_called()
    assert cache.get(resolver.LOCK_KEY) == "scheduled-pass"


def test_the_command_applies_to_a_redacting_project_only_with_parity_ok(
    settings, monkeypatch
):
    settings.TRACER_COLLECTOR_END_USER_RESOLVE_ENABLED = True
    monkeypatch.setattr(Command, "_any_redacts", lambda self, ids: True)
    monkeypatch.setattr(Command, "_require_engines", lambda self: None)
    monkeypatch.setattr(fp, "id_signer_parity", lambda **kwargs: "absent_peer")
    resolve = mock.Mock()
    monkeypatch.setattr(resolver, "resolve_range", resolve)

    with pytest.raises(CommandError, match="key parity is absent_peer"):
        call_command(
            CMD, "--project", str(uuid.uuid4()), "--apply", stdout=io.StringIO()
        )

    resolve.assert_not_called()
    assert cache.get(resolver.LOCK_KEY) is None


@pytest.mark.parametrize("apply", [False, True])
def test_the_command_derives_nothing_for_a_project_that_stopped_redacting(
    settings, fake_ch, enabled, monkeypatch, apply
):
    """Through the real resolve_range, with a --since reaching back past the
    scheduled pass: a project whose redaction is off now is counted under
    its own reason, and nothing is derived, read from its spans or written,
    with or without --apply. The count's gauge sweep classifies its rows as
    intentional."""
    settings.TRACER_COLLECTOR_END_USER_LAG_S = 0
    project = _project()
    monkeypatch.setattr(resolver, "_prepare_run", _prepare())
    monkeypatch.setattr(resolver, "_load_projects", lambda ids: {project.pk: project})
    monkeypatch.setattr(resolver, "_parity", lambda: "ok")
    monkeypatch.setattr(pii_settings, "pii_redaction_for_project", lambda p: False)
    monkeypatch.setattr(Command, "_any_redacts", lambda self, ids: False)
    derive = mock.Mock(side_effect=AssertionError("derived"))
    monkeypatch.setattr(otel_span_module, "derive_collector_end_user", derive)
    fake_ch.answer(resolver._GAUGE_UNITS_SQL, [(project.pk, DAY, 5)])
    fake_ch.answer(resolver._GAUGE_CANDIDATES_SQL, [(3,)])
    out = io.StringIO()
    args = ["--project", project.pk, "--since", "2026-01-01T00:00:00"]

    call_command(CMD, *args, *(["--apply"] if apply else []), stdout=out)

    text = out.getvalue()
    assert "skipped_not_redacting_now=1" in text
    assert "would_stamp" not in text and "restamped" not in text
    derive.assert_not_called()
    assert fake_ch.commands() == []
    sent = {sql for _kind, sql, _p, _s in fake_ch.statements}
    assert sent <= {resolver._GAUGE_UNITS_SQL, resolver._GAUGE_CANDIDATES_SQL}
    if apply:
        assert fake_ch.statements == []
    else:
        assert "intentional_not_redacting_now=" in text
    assert fake_ch.unknown == []
    assert cache.get(resolver.LOCK_KEY) is None


def test_the_command_reports_a_lost_lease_without_a_chained_error(monkeypatch):
    monkeypatch.setattr(Command, "_any_redacts", lambda self, ids: False)
    monkeypatch.setattr(
        resolver,
        "resolve_range",
        mock.Mock(side_effect=resolver.LeaseLost("lease_lost")),
    )

    with pytest.raises(CommandError) as raised:
        call_command(CMD, "--project", str(uuid.uuid4()), stdout=io.StringIO())

    assert str(raised.value) == "lease lost; stopped before the next write"
    assert raised.value.__cause__ is None and raised.value.__context__ is None


def test_a_revert_that_did_less_than_it_selected_fails(monkeypatch):
    shortfall = resolver.RevertShortfall(
        "revert", {"revert_selected": 2, "reverted": 1, "pass_id": "ab"}
    )
    monkeypatch.setattr(resolver, "revert_range", mock.Mock(side_effect=shortfall))
    out = io.StringIO()

    with pytest.raises(CommandError, match="reverted fewer spans than selected"):
        call_command(
            CMD,
            "--revert",
            "--project",
            str(uuid.uuid4()),
            "--version-min",
            "1",
            "--version-max",
            "2",
            "--apply",
            stdout=out,
        )

    assert "revert_selected=2" in out.getvalue()


def test_a_retire_that_retired_fewer_than_it_selected_fails(monkeypatch):
    revert = mock.Mock(
        return_value={
            "revert_selected": 2,
            "reverted": 2,
            "retire_expected": 3,
            "retired": 1,
            "retire_still_referenced": 1,
        }
    )
    monkeypatch.setattr(resolver, "revert_range", revert)

    with pytest.raises(CommandError, match="retired 2 of 3 selected"):
        call_command(
            CMD,
            "--revert",
            "--retire-end-users",
            "--all-projects",
            "--version-min",
            "1",
            "--version-max",
            "2",
            "--apply",
            stdout=io.StringIO(),
        )

    assert revert.call_args.kwargs["retire_end_users"] is True
    assert revert.call_args.kwargs["all_projects"] is True


# --- Revert and retire: selection before any write --------------------------------


@pytest.fixture
def revert_env(monkeypatch, fake_ch):
    project_id = str(uuid.uuid4())
    end_user_id = str(uuid.uuid4())
    monkeypatch.setattr(resolver, "_prepare_run", _prepare())
    # A candidate row is (end_user_id, is_deleted, first_seen - version in µs):
    # live and created by the resolver.
    state = {"written": 1, "candidates": [(end_user_id, 0, 1)], "retired": 1}
    fake_ch.answer(resolver._REVERT_DAYS_SQL, [(DAY,)])
    fake_ch.answer(
        resolver._REVERT_SELECT_SQL,
        [("llm", "svc", "trace-1", "span-1", NOW_US, 9_000_617, end_user_id)],
    )
    fake_ch.answer(resolver._RETIRE_CANDIDATES_SQL, lambda _s, _p: state["candidates"])
    fake_ch.answer(resolver._CH_NOW_NS_SQL, [(NOW_NS,)])
    fake_ch.answer(resolver._revert_sql(COLUMNS), None)
    fake_ch.answer(
        resolver._written_sql(keys_table="_revert", stamped=False),
        lambda _s, _p: [(state["written"], NOW_NS, NOW_NS)],
    )
    fake_ch.answer(resolver._RETIRE_REFERENCED_SQL, [(0,)])
    fake_ch.answer(resolver._RETIRE_SQL, None)
    fake_ch.answer(resolver._RETIRED_SQL, lambda _s, _p: [(state["retired"],)])
    yield project_id, state
    assert fake_ch.unknown == []


def _revert(project_id, **kwargs):
    return resolver.revert_range(
        project_ids=[project_id],
        version_min=1_000,
        version_max=10_000_000,
        apply=True,
        retire_end_users=True,
        sleep_between_chunks=0,
        **kwargs,
    )


def test_end_users_are_collected_and_retired_before_the_first_revert_write(
    revert_env, fake_ch
):
    project_id, _state = revert_env

    result = _revert(project_id)

    sqls = [sql for _kind, sql, _p, _s in fake_ch.statements]
    first_write = next(
        i for i, entry in enumerate(fake_ch.statements) if entry[0] == "command"
    )
    assert sqls.index(resolver._RETIRE_CANDIDATES_SQL) < first_write
    assert sqls.index(resolver._RETIRED_SQL) < sqls.index(resolver._revert_sql(COLUMNS))
    assert fake_ch.commands() == [resolver._RETIRE_SQL, resolver._revert_sql(COLUMNS)]
    # The orphan check leaves out the keys being reverted, which will carry
    # no end user once reverted.
    assert "NOT IN (SELECT" in resolver._RETIRE_SQL
    assert "FROM _revert_all)" in resolver._RETIRE_SQL
    assert result["revert_selected"] == result["reverted"] == 1
    assert result["retire_expected"] == result["retired"] == 1
    assert cache.get(resolver.LOCK_KEY) is None


def test_a_revert_cut_off_by_its_time_cap_leaves_no_collected_id_unretired(
    revert_env, fake_ch, monkeypatch
):
    """The first run retires the project's ids, then stops before its first
    revert chunk. A rerun of the same range finds the span still stamped,
    its id already retired, and reverts it; nothing is left to collect and
    nothing fails."""
    project_id, state = revert_env
    revert_chunk = resolver._revert_chunk
    cut_off = {"value": True}

    def chunk(*args, **kwargs):
        if cut_off["value"]:
            raise resolver.DeadlineReached("deadline_reached")
        return revert_chunk(*args, **kwargs)

    monkeypatch.setattr(resolver, "_revert_chunk", chunk)

    with pytest.raises(resolver.RevertShortfall) as raised:
        _revert(project_id)

    first = raised.value.result
    assert raised.value.reason == "deadline"
    assert first["retire_expected"] == first["retired"] == 1
    assert first.get("reverted", 0) == 0
    assert fake_ch.commands() == [resolver._RETIRE_SQL]

    # What end_users holds now: the id is deleted.
    end_user_id = state["candidates"][0][0]
    state["candidates"] = [(end_user_id, 1, -5)]
    cut_off["value"] = False
    second = _revert(project_id)

    assert second.get("retire_expected", 0) == 0
    assert second["retire_already_deleted"] == 1
    assert second["revert_selected"] == second["reverted"] == 1
    assert fake_ch.commands()[1:] == [resolver._revert_sql(COLUMNS)]


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"retired": 0}, "retire"),
        ({"written": 0}, "revert"),
        ({"candidates": []}, "nothing_collected"),
    ],
)
def test_a_revert_or_retire_shortfall_raises_with_its_counts(
    revert_env, fake_ch, change, reason
):
    project_id, state = revert_env
    state.update(change)

    with pytest.raises(resolver.RevertShortfall) as raised:
        _revert(project_id)

    assert raised.value.reason == reason
    assert raised.value.result["revert_selected"] == 1
    if reason == "retire":
        # The spans keep their ids, so a rerun collects them again.
        assert resolver._revert_sql(COLUMNS) not in fake_ch.commands()
        assert raised.value.result["revert_not_sent"] == 1


def test_the_revert_selects_by_a_mark_that_survives_merges():
    """The revert copies the latest stamped row with no end user, chosen by
    the reserved version residue, a version above the row's arrival and the
    stamp; it never reads the version before the restamp, which a merge may
    have removed."""
    select = resolver._REVERT_SELECT_SQL
    after_arrival = "argMax(_version > toUnixTimestamp64Nano(created_at), _version)"
    assert "v_latest % 1000 = {residue:UInt64}" in select
    assert f"{after_arrival} = 1" in select
    assert "argMax(tuple(end_user_id), _version).1 IS NOT NULL" in select
    assert "argMaxIf" not in select
    copy = resolver._revert_sql(COLUMNS)
    assert "CAST(NULL, 'Nullable(UUID)')" in copy
    assert "end_user_id IS NOT NULL AND is_deleted = 0" in copy
    assert copy.count("{residue:UInt64}") == 1
    assert "s._version = m.read_version" in copy


# --- The restamp guard -------------------------------------------------------------


def test_the_restamp_guard_is_still_latest_and_tuple_wrapped():
    sql = resolver._restamp_sql(COLUMNS)

    assert "argMax(tuple(end_user_id), _version).1 IS NULL" in sql
    assert "argMax(end_user_id, _version)" not in sql
    assert "argMax(is_deleted, _version) = 0" in sql
    assert "max(_version) FROM spans" in sql
    assert "s._version = m.read_version" in sql
    assert "LIMIT 1 BY" in sql
    assert "rowNumberInAllBlocks() * 1000" in sql
    # Simulated traces are dropped before the keys are sent, from one read per
    # project day, not scanned again by every chunk.
    assert "SELECT DISTINCT trace_id FROM spans" not in sql
    assert "FROM end_users FINAL" in sql and "WHERE is_deleted = 1" in sql
    for column in COLUMNS:
        assert f"`{column}`" in sql
    assert "argMax(tuple(end_user_id), _version).1 IS NULL" in resolver._STEP_B_SQL


def test_both_version_branches_carry_the_reserved_residue():
    expression = resolver._FRAGMENTS["NEW_VERSION"]
    assert expression.count("{base:UInt64}") == 1
    assert expression.count("{residue:UInt64}") == 1


# --- The gap gauge -----------------------------------------------------------------


def test_gauge_stage_one_takes_the_latest_version_over_every_version_of_a_key():
    """Only the inner key set is bounded by created_at; the outer read groups
    every version of those keys in the project's start_time day."""
    sql = resolver._GAUGE_CANDIDATES_SQL
    inner_start = sql.index("IN (")
    assert sql.count("created_at >=") == 1
    assert sql.index("created_at >=") > inner_start
    outer = sql[:inner_start]
    day_scope = "PREWHERE project_id = {p:UUID} AND toDate(start_time) = {day:Date}"
    assert day_scope in outer
    assert "argMax(tuple(end_user_id), _version).1 IS NULL" in sql[inner_start:]


def _gauge_scans(monkeypatch, outcome):
    """Patch Step B for the gauge: record each start position, and return a
    scan of *outcome* ``(keys_seen or None for the budget, finished)``."""
    scans = []

    def scan(run, pctx, day, lo, hi, *, mode, tally, key_budget=None, after=0, **_):
        assert mode == "gauge"
        seen, finished = outcome()
        seen = key_budget if seen is None else seen
        scans.append(after)
        return resolver._DayScan(
            finished=finished, last_kh=after + seen, keys_seen=seen
        )

    monkeypatch.setattr(resolver, "_scan_day", scan)
    return scans


def _gauge_sweep(run, sweep, project_id, prepared=None):
    partial = resolver._new_partial()
    pctx = resolver._Project(
        project=_project(project_id), project_id=project_id, org=ORG, redacting=True
    )
    prepared = prepared or (pctx, "ok", "")
    resolver._gauge_unit(run, sweep, partial, {}, prepared, project_id, DAY, 0, 10)
    resolver._gauge_finish(run, sweep, partial)
    return partial


def test_the_gauge_classify_cursor_moves_on_between_sweeps_and_wraps(
    fake_ch, monkeypatch
):
    fake_ch.answer(resolver._GAUGE_CANDIDATES_SQL, [(250,)])
    finished = {"value": False}
    scans = _gauge_scans(monkeypatch, lambda: (None, finished["value"]))
    run = _new_run(knobs={"GAUGE_CLASSIFY_KEYS_PER_PROJECT": 100})
    pid = str(uuid.uuid4())

    first = resolver._GaugeSweep(sweep_id="one")
    partial = _gauge_sweep(run, first, pid)
    # [created_at slice on the day grid, start day, key hash]
    assert first.cursor[pid] == [0, DAY.isoformat(), 100]
    assert partial["projects"][pid]["unclassified"] == 150

    second = resolver._GaugeSweep(sweep_id="two", cursor=first.cursor, rr=first.rr)
    _gauge_sweep(run, second, pid)
    assert second.cursor[pid] == [0, DAY.isoformat(), 200]

    finished["value"] = True
    third = resolver._GaugeSweep(sweep_id="three", cursor=second.cursor)
    _gauge_sweep(run, third, pid)
    assert scans == [0, 100, 200]
    assert pid not in third.cursor
    assert fake_ch.unknown == []


def test_two_slices_of_one_start_day_are_all_classified_within_the_bound(
    fake_ch, monkeypatch
):
    """Two created_at slices hold keys of the same start day with the same
    key hashes, more than the project's budget. Every key is classified
    within ceil(keys / budget) + 1 sweeps: the position names the slice, so
    the second slice is never read only above the first slice's position."""
    budget, per_slice = 100, 250
    slices = ((0, resolver._DAY_US), (resolver._DAY_US, 2 * resolver._DAY_US))
    keys = {lo: list(range(1, per_slice + 1)) for lo, _hi in slices}
    classified = set()

    def scan(_run, pctx, day, lo, hi, *, mode, tally, key_budget=None, after=0, **_):
        rest = [kh for kh in keys[lo] if kh > after]
        taken = rest[:key_budget]
        classified.update((lo, kh) for kh in taken)
        return resolver._DayScan(
            finished=len(rest) < key_budget,
            last_kh=taken[-1] if taken else after,
            keys_seen=len(taken),
        )

    monkeypatch.setattr(resolver, "_scan_day", scan)
    fake_ch.answer(resolver._GAUGE_CANDIDATES_SQL, [(per_slice,)])
    run = _new_run(knobs={"GAUGE_CLASSIFY_KEYS_PER_PROJECT": budget})
    pid = str(uuid.uuid4())
    pctx = resolver._Project(
        project=_project(pid), project_id=pid, org=ORG, redacting=True
    )
    total = per_slice * len(slices)
    bound = -(-total // budget) + 1
    cursor = {}
    for _sweep in range(bound):
        sweep = resolver._GaugeSweep(sweep_id="s", cursor=cursor)
        partial = resolver._new_partial()
        for lo, hi in slices:
            resolver._gauge_unit(
                run, sweep, partial, {}, (pctx, "ok", ""), pid, DAY, lo, hi
            )
        resolver._gauge_finish(run, sweep, partial)
        cursor = sweep.cursor
        assert "unclassified_stalled" not in partial["projects"][pid]

    assert len(classified) == total
    assert fake_ch.unknown == []


def test_the_gauge_keeps_its_classify_cursor_in_the_cache_between_sweeps(
    fake_ch, monkeypatch
):
    """Through ``_maybe_gauge`` and the cache: a completed sweep stores each
    project's position, the next sweep's Step B starts from it, and a sweep
    cut off part-way is stored whole and resumed with that position."""
    pid = str(uuid.uuid4())
    run = _new_run(knobs={"GAUGE_DAYS": 1, "GAUGE_CLASSIFY_KEYS_PER_PROJECT": 100})
    run.ch_now_us = NOW_US
    first_lo = NOW_US - resolver._DAY_US
    position = [resolver._slice_start(first_lo), DAY.isoformat()]
    monkeypatch.setattr(resolver, "_load_projects", lambda ids: {pid: _project(pid)})
    monkeypatch.setattr(pii_settings, "pii_redaction_for_project", lambda p: True)
    monkeypatch.setattr(resolver, "_engines_ready", lambda: True)
    fake_ch.answer(
        resolver._GAUGE_UNITS_SQL,
        lambda _s, p: [(pid, DAY, 5)] if p["lo"] == first_lo else [],
    )
    fake_ch.answer(resolver._GAUGE_CANDIDATES_SQL, [(250,)])
    scans = []
    cut_off = {"value": False}

    def scan(_run, pctx, day, lo, hi, *, mode, tally, key_budget=None, after=0, **_):
        if cut_off["value"]:
            cut_off["value"] = False
            raise resolver.DeadlineReached("deadline_reached")
        scans.append(after)
        return resolver._DayScan(
            finished=False, last_kh=after + key_budget, keys_seen=key_budget
        )

    monkeypatch.setattr(resolver, "_scan_day", scan)
    aged = NOW_US - run.knobs["GAUGE_INTERVAL_S"] * US - 1

    def gauge():
        resolver._maybe_gauge(run, NOW_US - HOUR_US, {}, "ok")
        return cache.get(resolver.GAUGE_CURSOR_KEY)

    assert gauge() == {"cursor": {pid: [*position, 100]}, "rr": ""}
    assert cache.get(resolver.GAUGE_LAST_KEY) == NOW_US

    cache.set(resolver.GAUGE_LAST_KEY, aged, None)
    assert gauge()["cursor"][pid] == [*position, 200]
    assert scans == [0, 100]

    cache.set(resolver.GAUGE_LAST_KEY, aged, None)
    cut_off["value"] = True
    stored = gauge()
    assert stored["sweep_id"]
    assert stored["cursor"][pid] == [*position, 200]
    assert cache.get(resolver.GAUGE_LAST_KEY) == aged

    with capture_logs() as logs:
        resumed = gauge()

    assert scans == [0, 100, 200]
    assert resumed == {"cursor": {pid: [*position, 300]}, "rr": ""}
    gap = next(e for e in logs if e["event"] == "collector_end_user_gap")
    assert gap["sweep_id"] == stored["sweep_id"]
    assert fake_ch.unknown == []


def test_a_project_that_classified_nothing_raises_gauge_blind(fake_ch, monkeypatch):
    fake_ch.answer(resolver._GAUGE_CANDIDATES_SQL, [(10,)])
    _gauge_scans(monkeypatch, lambda: (0, False))
    run = _new_run()
    pid = str(uuid.uuid4())

    with capture_logs() as logs:
        partial = _gauge_sweep(run, resolver._GaugeSweep(sweep_id="s"), pid)

    assert partial["projects"][pid]["unclassified_stalled"] == 1
    assert any(e.get("alarm") == "gauge_blind" for e in logs)


def test_the_sweep_budget_rotates_to_the_project_it_starved(fake_ch, monkeypatch):
    fake_ch.answer(resolver._GAUGE_CANDIDATES_SQL, [(10,)])
    _gauge_scans(monkeypatch, lambda: (None, True))
    run = _new_run(knobs={"GAUGE_CLASSIFY_KEYS_PER_SWEEP": 0})
    early, late = sorted(str(uuid.uuid4()) for _ in range(2))

    sweep = resolver._GaugeSweep(sweep_id="s")
    partial = _gauge_sweep(run, sweep, late)

    assert partial["projects"][late]["unclassified"] == 10
    assert sweep.rr == late
    following = resolver._GaugeSweep(sweep_id="t", rr=sweep.rr)
    units = sorted([(early, DAY), (late, DAY)], key=lambda u: following.unit_key(*u))
    assert units[0][0] == late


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
    fake_ch, monkeypatch, prepared, counter
):
    fake_ch.answer(resolver._GAUGE_CANDIDATES_SQL, [(7,)])
    scans = _gauge_scans(monkeypatch, lambda: (None, True))
    pid = str(uuid.uuid4())
    sweep = resolver._GaugeSweep(sweep_id="s")

    partial = _gauge_sweep(_new_run(), sweep, pid, prepared)

    assert partial["projects"][pid] == {"candidates": 7, counter: 7}
    assert scans == []


def test_the_gauge_counts_rows_of_a_project_that_stopped_redacting_as_intended(
    fake_ch, monkeypatch
):
    """Through ``_maybe_gauge`` and the real project preparation: rows left
    NULL while the project redacted, read after its redaction was turned off,
    are counted as intentional under their own name, never as a row the pass
    missed, and raise no alarm."""
    pid = str(uuid.uuid4())
    run = _new_run(knobs={"GAUGE_DAYS": 1})
    run.ch_now_us = NOW_US
    first_lo = NOW_US - resolver._DAY_US
    monkeypatch.setattr(resolver, "_load_projects", lambda ids: {pid: _project(pid)})
    monkeypatch.setattr(pii_settings, "pii_redaction_for_project", lambda p: False)
    monkeypatch.setattr(
        resolver, "_scan_day", mock.Mock(side_effect=AssertionError("scanned"))
    )
    fake_ch.answer(
        resolver._GAUGE_UNITS_SQL,
        lambda _s, p: [(pid, DAY, 5)] if p["lo"] == first_lo else [],
    )
    fake_ch.answer(resolver._GAUGE_CANDIDATES_SQL, [(7,)])

    with capture_logs() as logs:
        resolver._maybe_gauge(run, NOW_US - HOUR_US, {}, "ok")

    gap = next(e for e in logs if e["event"] == "collector_end_user_gap")
    assert gap["projects"] == {
        pid: {"candidates": 7, "intentional_not_redacting_now": 7}
    }
    assert gap["totals"].get("would_stamp", 0) == 0
    assert run.counts.get("gauge_would_stamp", 0) == 0
    assert not [e for e in logs if e["event"] == "collector_end_user_alarm"]
    assert fake_ch.unknown == []


def test_an_overflowing_gauge_slice_is_split_once_then_counted_truncated(
    fake_ch, monkeypatch
):
    calls = {"n": 0}
    limit = {"overflows": 1}

    def candidates(_sql, _parameters):
        calls["n"] += 1
        if calls["n"] <= limit["overflows"]:
            raise RuntimeError("Code: 307. DB::Exception: too many bytes")
        return [(0,)]

    fake_ch.answer(resolver._GAUGE_CANDIDATES_SQL, candidates)
    _gauge_scans(monkeypatch, lambda: (None, True))
    pid = str(uuid.uuid4())

    split = _gauge_sweep(_new_run(), resolver._GaugeSweep(sweep_id="s"), pid)
    assert "gauge_truncated" not in split["projects"].get(pid, {})
    assert calls["n"] == 3

    calls["n"], limit["overflows"] = 0, 3
    cache.delete(resolver.LOCK_KEY)
    with capture_logs() as logs:
        truncated = _gauge_sweep(_new_run(), resolver._GaugeSweep(sweep_id="t"), pid)

    assert truncated["projects"][pid]["gauge_truncated"] == 1
    assert truncated["truncated"] == [[0, 10, pid]]
    assert any(e.get("alarm") == "gauge_blind" for e in logs)
    gap = next(e for e in logs if e["event"] == "collector_end_user_gap")
    assert set(gap["projects"]) == {pid}
