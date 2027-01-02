import contextvars
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest
import requests

from tfc.temporal.backfill.minimal_backfill import (
    SPANS_SORT_KEY,
    SpanPatch,
    VapiBackfillInput,
    VapiMinimalBackfillWorkflow,
    VapiSpanKey,
    VapiSpanPage,
    _artifacts,
    _canonical_call_id,
    _ch_call_id,
    _ch_extra_predicate,
    _ch_map_predicate,
    _ch_predicate,
    _ch_scan_settings,
    _ch_shape,
    _download,
    _extra_artifacts,
    _heartbeats,
    _is_retryable,
    _is_vapi_url,
    _json_replace,
    _proof_rows,
    _require_spans_engine,
    _row_artifacts,
    _stored,
    _update_pg,
    _valid_direct_audio,
    _validate_storage_stat,
    _verify_proof_gate,
    get_activities,
    get_workflows,
)


def span_key(span_id="s1", version=1, **values):
    """A page row; ``values`` replaces any other part of its identity."""
    identity = {
        "observation_type": "conversation",
        "service_name": "svc",
        "start_time": "2026-01-02 03:04:05.000006",
        "trace_id": "trace-1",
        **values,
    }
    return VapiSpanKey(span_id=span_id, version=version, **identity)


def payload(url="https://storage.vapi.ai/call.wav"):
    return {
        "other": {"keep": True},
        "vapi": {
            "id": "call-1",
            "artifact": {
                "recording": {
                    "mono": {
                        "combinedUrl": url,
                        "customerUrl": url + "?customer",
                        "assistantUrl": url + "?assistant",
                    },
                    "stereoUrl": url + "?stereo",
                }
            },
            "recording": {"combined": url},
        },
    }


def test_extracts_all_four_artifacts_and_call_id():
    call_id, found = _artifacts(payload())
    assert call_id == "call-1"
    assert set(found) == {"mono_combined", "mono_customer", "mono_assistant", "stereo"}


def test_row_artifacts_includes_top_level_only_urls():
    # Patch class name check via real type-like object
    class CallExecution:
        provider_call_data: Any = None
        recording_url: str | None = None
        stereo_recording_url: str | None = None
        service_provider_call_id: str | None = None

    row = CallExecution()
    row.provider_call_data = None
    row.recording_url = "https://storage.vapi.ai/only-top.wav"
    row.stereo_recording_url = None
    row.service_provider_call_id = "full-call-id-from-ce"
    call_id, found = _row_artifacts(row)
    assert call_id == "full-call-id-from-ce"
    assert found["mono_combined"].endswith("only-top.wav")


def test_snapshot_never_uses_truncated_service_provider_call_id():
    class CallExecution:
        service_provider_call_id = "full-parent-call-id-abcdefghijklmnopqrstuvwxyz"

    class CallExecutionSnapshot:
        provider_call_data: dict[str, Any]
        service_provider_call_id: str
        call_execution: Any
        recording_url: str | None
        stereo_recording_url: str | None

    snap = CallExecutionSnapshot()
    snap.provider_call_data = {"vapi": {}}  # no nested id
    snap.service_provider_call_id = "truncated-id"
    snap.call_execution = CallExecution()
    snap.recording_url = None
    snap.stereo_recording_url = None
    call_id = _canonical_call_id(snap, None)
    assert call_id == "full-parent-call-id-abcdefghijklmnopqrstuvwxyz"
    assert call_id != "truncated-id"


def test_update_pg_replaces_all_exact_paths_and_preserves_unrelated_data(monkeypatch):
    old, new = (
        "https://storage.vapi.ai/call.wav",
        "https://fi-content.s3.amazonaws.com/call.mp3",
    )

    class FakeQuerySet:
        def __init__(self, obj):
            self._obj = obj

        def select_for_update(self):
            return self

        def get(self, pk):
            assert pk == self._obj.pk
            return self._obj

    class FakeManager:
        def __init__(self, obj):
            self._obj = obj

        def select_for_update(self):
            return FakeQuerySet(self._obj)

    class FakeRow:
        objects = None

        def __init__(self):
            self.pk = 42
            self.provider_call_data = payload(old)
            self.recording_url = old
            self.stereo_recording_url = None
            self.saved = []

        def save(self, update_fields=None):
            self.saved.extend(update_fields or [])

    row = FakeRow()
    FakeRow.objects = FakeManager(row)

    class _Atomic:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(
        "django.db.transaction.atomic",
        lambda *a, **k: _Atomic(),
    )
    assert _update_pg(row, "mono_combined", old, new)
    assert row.recording_url == new
    assert (
        row.provider_call_data["vapi"]["artifact"]["recording"]["mono"]["combinedUrl"]
        == new
    )
    assert row.provider_call_data["vapi"]["recording"]["combined"] == new
    assert row.provider_call_data["other"] == {"keep": True}
    assert set(row.saved) == {"recording_url", "provider_call_data"}


def test_json_replace_only_changes_exact_urls():
    old, new = "https://storage.vapi.ai/a.wav", "https://s3/a.wav"
    value, changed = _json_replace(
        '{"nested":["https://storage.vapi.ai/a.wav","keep"]}', {old: new}
    )
    assert changed
    assert new in value and "keep" in value


def test_json_replace_ignores_embedded_non_exact_urls():
    old, new = "https://storage.vapi.ai/a.wav", "https://s3/a.wav"
    raw = '{"raw_log":"prefix https://storage.vapi.ai/a.wav suffix"}'
    value, changed = _json_replace(raw, {old: new})
    assert not changed
    assert old in value
    assert new not in value


def test_json_replace_errors_on_invalid_json_when_rewrite_required():
    with pytest.raises(ValueError, match="not valid JSON"):
        _json_replace(
            "not-json https://storage.vapi.ai/x.wav",
            {"https://storage.vapi.ai/x.wav": "https://s3.example/x.wav"},
        )


def test_run_id_default_is_unique_per_input():
    first = VapiBackfillInput()
    second = VapiBackfillInput()
    assert first.run_id != second.run_id
    assert first.run_id.startswith("vapi_recording_backfill_")
    assert second.run_id.startswith("vapi_recording_backfill_")


def test_url_classification_and_registration_factories():
    assert _is_vapi_url("https://storage.vapi.ai/a.wav")
    assert not _is_vapi_url("https://example.com/a.wav")
    assert len(get_workflows()) == 1
    assert len(get_activities()) == 4


def test_ch_call_id_prefers_vapi_normalizer_attribute():
    assert _ch_call_id({"vapi.call_id": "call-from-vapi"}) == "call-from-vapi"
    assert _ch_call_id({}, "call-from-extra") == "call-from-extra"


def test_extracts_artifacts_from_attributes_extra():
    call_id, found = _extra_artifacts(
        '{"raw_log":{"id":"call-2","artifact":{"recording":{"mono":{"customerUrl":"https://storage.vapi.ai/customer.wav"}}}}}'
    )
    assert call_id == "call-2"
    assert found == {"mono_customer": "https://storage.vapi.ai/customer.wav"}


def test_destination_head_validation_rejects_empty_or_non_audio():
    with pytest.raises(RuntimeError):
        _validate_storage_stat(SimpleNamespace(size=0, content_type="audio/mpeg"))
    with pytest.raises(RuntimeError):
        _validate_storage_stat(SimpleNamespace(size=12, content_type="text/plain"))
    _validate_storage_stat(SimpleNamespace(size=12, content_type="audio/wav"))


def test_retry_classification_typed_vapi_errors():
    from tracer.utils.vapi_recording import (
        VapiArtifactNotReadyError,
        VapiAuthError,
        VapiRateLimitError,
    )

    assert _is_retryable(requests.Timeout())
    assert _is_retryable(VapiRateLimitError("slow"))
    assert _is_retryable(VapiArtifactNotReadyError("pending"))
    assert not _is_retryable(VapiAuthError("nope"))
    assert not _is_retryable(ValueError("bad source data"))
    predicate = _ch_predicate("attrs_string", "attributes_extra")
    assert "storage.vapi.ai" in predicate and "api.vapi.ai" in predicate
    assert "position(attrs_string['recording_url'], 'vapi')" not in predicate
    map_only = _ch_map_predicate("attrs_string")
    assert "attributes_extra" not in map_only
    assert "storage.vapi.ai" in map_only
    extra_only = _ch_extra_predicate("attributes_extra")
    assert "attrs_string" not in extra_only
    assert "position(attributes_extra, 'storage.vapi.ai')" in extra_only
    # Full predicate is map OR extra, never a bare cold full-table requirement.
    assert map_only in predicate and "OR" in predicate
    settings = _ch_scan_settings(max_memory_bytes=1024)
    assert settings["max_memory_usage"] == 1024
    assert settings["max_threads"] >= 1


@pytest.mark.parametrize(
    "engine",
    [
        "ReplacingMergeTree",
        "ReplicatedReplacingMergeTree",
        "SharedReplacingMergeTree",
    ],
)
def test_spans_engine_that_final_can_settle_is_accepted(engine):
    _require_spans_engine(
        SimpleNamespace(execute=lambda query: [(engine, SPANS_SORT_KEY)])
    )


@pytest.mark.parametrize(
    "rows",
    [
        [("Distributed", "")],
        [("MergeTree", SPANS_SORT_KEY)],
        [("ReplacingMergeTree", "project_id, trace_id, id")],
        [],
    ],
)
def test_any_other_spans_table_is_refused(rows):
    with pytest.raises(RuntimeError, match="ReplacingMergeTree spans table"):
        _require_spans_engine(SimpleNamespace(execute=lambda query: rows))


def test_heartbeats_continue_while_a_statement_blocks(monkeypatch):
    from tfc.temporal.backfill import minimal_backfill as mb

    # Like the SDK's activity context: visible only in a copy of this context.
    activity_context: contextvars.ContextVar[str] = contextvars.ContextVar("activity")
    activity_context.set("this activity")
    beats: list[tuple[str, tuple[Any, ...]]] = []
    enough = threading.Event()

    def heartbeat(*details):
        beats.append((activity_context.get(), details))
        if len(beats) == 1:
            raise RuntimeError("one beat is lost")
        enough.set()

    monkeypatch.setattr(mb.activity, "heartbeat", heartbeat)
    monkeypatch.setattr(mb, "HEARTBEAT_SECONDS", 0.001)
    with _heartbeats(3, 2, 1):
        assert enough.wait(10)
    assert beats[1] == ("this activity", (3, 2, 1))
    stopped_at = len(beats)
    time.sleep(0.05)
    assert len(beats) == stopped_at


@pytest.mark.asyncio
async def test_workflow_signal_state_transitions():
    flow: Any = VapiMinimalBackfillWorkflow()
    await flow.pause()
    assert flow.paused
    await flow.resume()
    assert not flow.paused
    await flow.cancel()
    assert flow.cancelled
    assert flow.status()["cancelled"] is True


def test_proof_gate_detects_unrelated_column_change_and_missing_spans():
    # light row: id, attrs_string, _version, attributes_extra, other_hash, identity
    stored = ["id", "attrs_string", "attributes_extra", "_version", "name", "input"]
    key = span_key()
    patch = SpanPatch(key=key, patch_map={"recording_url": "s3"})

    class FakeCH:
        def __init__(self, rows):
            self.rows = rows

        def execute(self, query, params=None, settings=None):
            if "system.mutations" in query:
                return [(0,)]
            if "system.merges" in query:
                return [(0, 0)]
            return self.rows

    before = {
        key.identity: (
            "s1",
            {"recording_url": "old", "keep_me": "yes"},
            1,
            "{}",
            111,  # other_hash
            *key.identity,
        )
    }
    with pytest.raises(RuntimeError, match="unrelated wide columns"):
        _verify_proof_gate(
            ch=FakeCH(
                [
                    (
                        "s1",
                        {"recording_url": "s3", "keep_me": "yes"},
                        2,
                        "{}",
                        999,  # hash changed => wide col clobber
                        *key.identity,
                    )
                ]
            ),
            stored=stored,
            active="attrs_string",
            extra="attributes_extra",
            project_id="p1",
            before=before,
            patches=[patch],
        )
    with pytest.raises(RuntimeError, match="lost spans"):
        _verify_proof_gate(
            ch=FakeCH([]),
            stored=stored,
            active="attrs_string",
            extra="attributes_extra",
            project_id="p1",
            before=before,
            patches=[patch],
        )
    # The same span id under another type is another row: it does not stand in.
    other = span_key(observation_type="llm")
    with pytest.raises(RuntimeError, match="lost spans"):
        _verify_proof_gate(
            ch=FakeCH([("s1", {"recording_url": "s3"}, 2, "{}", 111, *other.identity)]),
            stored=stored,
            active="attrs_string",
            extra="attributes_extra",
            project_id="p1",
            before=before,
            patches=[patch],
        )


def test_proof_gate_accepts_mapupdate_patch_and_preserves_other_keys():
    stored = ["id", "attrs_string", "attributes_extra", "_version", "name", "input"]
    key = span_key()
    patch = SpanPatch(
        key=key, patch_map={"recording_url": "s3"}, extra='{"nested":"s3"}'
    )

    class FakeCH:
        def execute(self, query, params=None, settings=None):
            if "system.mutations" in query:
                return [(0,)]
            if "system.merges" in query:
                return [(0, 0)]
            # id, map, version, extra, other_hash, identity
            return [
                (
                    "s1",
                    {"recording_url": "s3", "keep_me": "yes"},
                    2,
                    '{"nested":"s3"}',
                    111,
                    *key.identity,
                )
            ]

    before = {
        key.identity: (
            "s1",
            {"recording_url": "old", "keep_me": "yes"},
            1,
            '{"nested":"old"}',
            111,
            *key.identity,
        )
    }
    _verify_proof_gate(
        ch=FakeCH(),
        stored=stored,
        active="attrs_string",
        extra="attributes_extra",
        project_id="p1",
        before=before,
        patches=[patch],
    )


def test_proof_gate_detects_clobbered_unrelated_map_key():
    stored = ["id", "attrs_string", "attributes_extra", "_version", "name", "input"]
    key = span_key()
    patch = SpanPatch(key=key, patch_map={"recording_url": "s3"})

    class FakeCH:
        def execute(self, query, params=None, settings=None):
            if "system.mutations" in query:
                return [(0,)]
            if "system.merges" in query:
                return [(0, 0)]
            return [
                (
                    "s1",
                    {"recording_url": "s3", "keep_me": "NOPE"},
                    2,
                    "{}",
                    111,
                    *key.identity,
                )
            ]

    before = {
        key.identity: (
            "s1",
            {"recording_url": "old", "keep_me": "yes"},
            1,
            "{}",
            111,
            *key.identity,
        )
    }
    with pytest.raises(RuntimeError, match="clobbered unrelated key keep_me"):
        _verify_proof_gate(
            ch=FakeCH(),
            stored=stored,
            active="attrs_string",
            extra="attributes_extra",
            project_id="p1",
            before=before,
            patches=[patch],
        )


def test_proof_light_select_never_includes_wide_columns():
    from tfc.temporal.backfill.minimal_backfill import _proof_light_select

    light, hash_expr = _proof_light_select(
        [
            "id",
            "attrs_string",
            "attributes_extra",
            "_version",
            "input",
            "output",
            "name",
        ],
        "attrs_string",
        "attributes_extra",
        "_version",
    )
    assert light == ["id", "attrs_string", "_version", "attributes_extra"]
    assert "input" not in light and "output" not in light
    assert "input" in hash_expr and "output" in hash_expr
    assert "cityHash64" in hash_expr


def test_proof_hash_reads_json_columns_as_text():
    from tfc.temporal.backfill.minimal_backfill import _proof_light_select

    # cityHash64 does not take the JSON type of these two columns.
    _light, hash_expr = _proof_light_select(
        ["id", "attrs_string", "_version", "name", "resource_attrs", "metadata"],
        "attrs_string",
        None,
        "_version",
    )
    assert hash_expr == (
        "cityHash64(tuple(name, toJSONString(resource_attrs), toJSONString(metadata)))"
    )


def test_dedicated_worker_rejects_multiple_activity_slots(monkeypatch):
    from tfc.temporal.backfill.start_backfill_worker import main

    monkeypatch.setenv("BACKFILL_MAX_CONCURRENT_ACTIVITIES", "2")
    with pytest.raises(ValueError, match="must be 1"):
        main()


def test_clickhouse_shape_requires_v2_and_refuses_v1(monkeypatch):
    import tracer.services.clickhouse.schema as schema

    class FakeCH:
        def __init__(self, columns):
            self.columns = columns

        def execute(self, query, params=None, settings=None):
            return list(self.columns.items())

    monkeypatch.setattr(schema, "detect_spans_table_shape", lambda execute: "v1")
    with pytest.raises(RuntimeError, match="requires spans v2"):
        _ch_shape(
            FakeCH(
                {
                    "span_attr_str": "Map(String,String)",
                    "span_attributes_raw": "String",
                }
            )
        )
    monkeypatch.setattr(schema, "detect_spans_table_shape", lambda execute: "v2")
    assert _ch_shape(
        FakeCH({"attrs_string": "Map(String,String)", "attributes_extra": "String"})
    )[0:2] == ("attrs_string", "attributes_extra")


def test_reconcile_map_only_all_projects_and_day_chunked_extra(monkeypatch):
    """Reconcile must never issue a project-wide attributes_extra cold scan."""
    from tfc.temporal.backfill import minimal_backfill as mb

    queries: list[str] = []

    class FakeCH:
        def execute(self, query, params=None, settings=None):
            queries.append(query)
            q = " ".join(query.split())
            if "GROUP BY project_id" in q:
                return [("p1", 10), ("p2", 5)]
            if "toString(toDate(start_time))" in q or "GROUP BY day" in q:
                return [("2026-07-01",), ("2026-06-30",)]
            if "count()" in q and "toDate(start_time)" in q:
                # day-chunked extra-only
                return [(3 if params and params.get("day") == "2026-07-01" else 2,)]
            if "count()" in q and "project_id=%(project)s" in q:
                return [(7,)]
            if "system.columns" in q:
                return [
                    ("attrs_string", "Map(String, String)"),
                    ("attributes_extra", "String"),
                    ("_version", "UInt64"),
                    ("is_deleted", "UInt8"),
                ]
            return []

    monkeypatch.setattr(
        "tracer.services.clickhouse.client.get_clickhouse_client",
        lambda: FakeCH(),
    )
    # Force shape without real CH.
    monkeypatch.setattr(
        mb,
        "_ch_shape",
        lambda ch: (
            "attrs_string",
            "attributes_extra",
            "Map(String, String)",
            "_version",
            "is_deleted",
        ),
    )

    all_projects = mb.reconcile_backfill_sample(
        mb.VapiBackfillInput(source="observability", project_id=None)
    )
    assert all_projects["scope"] == "all projects"
    assert all_projects["mode"] == "map_only_all_projects"
    assert all_projects["map_pending_total"] == 15
    assert all_projects["projects"] == 2
    # No query should scan attributes_extra without a day bound in all-project mode.
    for q in queries:
        if "attributes_extra" in q:
            assert "toDate(start_time)" in q

    queries.clear()
    one = mb.reconcile_backfill_sample(
        mb.VapiBackfillInput(
            source="observability", project_id="11111111-1111-1111-1111-111111111111"
        )
    )
    assert one["scope"] == "one project"
    assert one["map_pending"] == 7
    assert one["extra_pending"] == 5  # 3 + 2 day chunks
    assert one["spans_pending"] == 12
    # Extra counts must be day-scoped.
    extra_queries = [q for q in queries if "attributes_extra" in q and "count()" in q]
    assert extra_queries
    assert all("toDate(start_time)" in q for q in extra_queries)


def test_valid_direct_audio_uses_existing_detector(monkeypatch):
    from simulate.temporal.utils import async_storage as storage_helpers

    class HtmlResp:
        content = b"<!doctype html><html>expired</html>"
        headers = {"Content-Type": "text/html"}

    class EmptyResp:
        content = b""
        headers = {"Content-Type": "audio/wav"}

    class GoodResp:
        content = b"fake-aac-or-wav-bytes-here"
        headers = {"Content-Type": "audio/aac"}

    assert _valid_direct_audio(HtmlResp()) is None
    assert _valid_direct_audio(EmptyResp()) is None

    # Detector accepts this body as a supported extension (aac/wav/etc.).
    monkeypatch.setattr(
        storage_helpers, "_detected_audio_extension", lambda content: "aac"
    )
    assert _valid_direct_audio(GoodResp()) == (GoodResp.content, "aac")

    # Detector rejection (unsupported / non-audio) falls through.
    monkeypatch.setattr(
        storage_helpers,
        "_detected_audio_extension",
        lambda content: (_ for _ in ()).throw(ValueError("bad")),
    )
    assert _valid_direct_audio(GoodResp()) is None


def test_download_prefers_authenticated_api_when_key_present(monkeypatch):
    """API-first: with key+call_id+artifact, never hit public CDN."""
    from tracer.utils.vapi_recording import VapiRecordingService

    def boom(*a, **k):
        raise AssertionError("safe_fetch must not run when authenticated API works")

    monkeypatch.setattr("tfc.utils.ssrf_guard.safe_fetch", boom)
    monkeypatch.setenv("VAPI_API_RATE_LIMIT_PER_SECOND", "5")
    monkeypatch.setattr(
        VapiRecordingService,
        "artifact_for_url_type",
        staticmethod(lambda kind: "recording"),
    )
    monkeypatch.setattr(
        VapiRecordingService,
        "download_artifact_sync",
        staticmethod(lambda call_id, artifact, api_key: b"from-api"),
    )
    monkeypatch.setattr(
        "tfc.temporal.backfill.minimal_backfill._wait_for_api_slot", lambda rate: None
    )
    called = {"n": 0}

    def provider():
        called["n"] += 1
        return "secret-key"

    data, ext = _download(
        "https://storage.vapi.ai/call.wav", "call-1", "mono_combined", provider
    )
    assert data == b"from-api"
    assert ext is None
    assert called["n"] == 1


def test_download_api_works_without_rate_limit_env(monkeypatch):
    """Rate limit env only throttles; it no longer gates API access."""
    from tracer.utils.vapi_recording import VapiRecordingService

    monkeypatch.delenv("VAPI_API_RATE_LIMIT_PER_SECOND", raising=False)
    monkeypatch.setattr(
        VapiRecordingService,
        "artifact_for_url_type",
        staticmethod(lambda kind: "recording"),
    )
    monkeypatch.setattr(
        VapiRecordingService,
        "download_artifact_sync",
        staticmethod(lambda call_id, artifact, api_key: b"from-api"),
    )
    waited = {"n": 0}
    monkeypatch.setattr(
        "tfc.temporal.backfill.minimal_backfill._wait_for_api_slot",
        lambda rate: waited.__setitem__("n", waited["n"] + 1),
    )
    data, ext = _download(
        "https://storage.vapi.ai/dead.wav",
        "call-1",
        "mono_combined",
        lambda: "secret",
    )
    assert data == b"from-api"
    assert ext is None
    assert waited["n"] == 0  # rate<=0 skips slot wait


def test_download_falls_back_to_direct_url_when_no_api_key(monkeypatch):
    from simulate.temporal.utils import async_storage as storage_helpers
    from tfc.utils.ssrf_guard import SsrfResponse

    monkeypatch.setattr(
        "tfc.utils.ssrf_guard.safe_fetch",
        lambda *a, **k: SsrfResponse(
            200,
            {"Content-Type": "audio/mpeg"},
            b"ID3-or-aac-payload-bytes",
            "https://example.com/call.wav",
        ),
    )
    monkeypatch.setattr(
        storage_helpers, "_detected_audio_extension", lambda content: "mp3"
    )
    data, ext = _download(
        "https://example.com/call.wav", "call-1", "mono_combined", lambda: None
    )
    assert data == b"ID3-or-aac-payload-bytes"
    assert ext == "mp3"


def test_download_fails_when_no_key_and_direct_url_dead(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("dns dead")

    monkeypatch.setattr("tfc.utils.ssrf_guard.safe_fetch", boom)
    with pytest.raises(RuntimeError, match="Vapi API key unavailable"):
        _download(
            "https://storage.vapi.ai/call.wav",
            "call-1",
            "mono_combined",
            lambda: None,
        )


def test_api_key_inbound_uses_system_env_key(monkeypatch):
    from tfc.temporal.backfill import minimal_backfill as mb

    monkeypatch.setenv("VAPI_API_KEY", "system-fagi-key")

    class TE:
        agent_definition_id = None
        run_test = None

    class Call:
        call_metadata = {"call_direction": "inbound"}
        service_provider_call_id = "call-1"
        provider_call_data = {"vapi": {"id": "call-1"}}
        test_execution = TE()

    class Row:
        provider_call_data = {"vapi": {"id": "call-1"}}

    row = Row()
    monkeypatch.setattr(mb, "_call", lambda r: Call())
    monkeypatch.setattr(
        "tracer.utils.vapi_recording.VapiRecordingService.get_api_key_for_project",
        staticmethod(lambda pid: (_ for _ in ()).throw(AssertionError("project"))),
    )
    assert mb._api_key(row, "proj", "call-1") == "system-fagi-key"


def test_api_key_outbound_uses_agent_definition(monkeypatch):
    from tfc.temporal.backfill import minimal_backfill as mb

    monkeypatch.setenv("VAPI_API_KEY", "system-fagi-key")

    class TE:
        agent_definition_id = "agent-1"
        run_test = None

    class Call:
        call_metadata = {"call_direction": "outbound"}
        service_provider_call_id = "call-1"
        provider_call_data = {"vapi": {"id": "call-1"}}
        test_execution = TE()

    class Row:
        provider_call_data = {"vapi": {"id": "call-1"}}

    row = Row()
    monkeypatch.setattr(mb, "_call", lambda r: Call())
    monkeypatch.setattr(mb, "_project_organization_id", lambda pid: "org-1")
    monkeypatch.setattr(
        mb, "_org_agent_api_key", lambda aid, org: f"agent-key-{aid}-{org}"
    )
    assert mb._api_key(row, "proj", "call-1") == "agent-key-agent-1-org-1"


def test_api_key_outbound_falls_back_to_system_when_agent_missing(monkeypatch):
    from tfc.temporal.backfill import minimal_backfill as mb

    monkeypatch.setenv("VAPI_API_KEY", "system-fagi-key")

    class TE:
        agent_definition_id = "agent-1"
        run_test = None

    class Call:
        call_metadata = {"call_direction": "outbound"}
        service_provider_call_id = "call-1"
        provider_call_data = {"vapi": {"id": "call-1"}}
        test_execution = TE()

    class Row:
        provider_call_data = {"vapi": {"id": "call-1"}}

    row = Row()
    monkeypatch.setattr(mb, "_call", lambda r: Call())
    monkeypatch.setattr(mb, "_project_organization_id", lambda pid: "org-1")
    monkeypatch.setattr(mb, "_org_agent_api_key", lambda aid, org: None)
    monkeypatch.setattr(
        "tracer.utils.vapi_recording.VapiRecordingService.get_api_key_for_project",
        staticmethod(lambda pid: None),
    )
    assert mb._api_key(row, "proj", "call-1") == "system-fagi-key"


def test_api_key_for_attributes_uses_project_customer_key(monkeypatch):
    from tfc.temporal.backfill import minimal_backfill as mb

    monkeypatch.delenv("VAPI_API_KEY", raising=False)
    monkeypatch.setattr(mb, "_project_organization_id", lambda pid: "org-1")
    monkeypatch.setattr(
        "tracer.utils.vapi_recording.VapiRecordingService.get_api_key_for_project",
        staticmethod(lambda pid: f"proj-key-{pid}"),
    )
    assert mb._api_key_for_attributes({}, "p1", "call-1") == "proj-key-p1"


def test_api_key_for_attributes_system_key_only_for_verified_org_call(monkeypatch):
    from tfc.temporal.backfill import minimal_backfill as mb

    monkeypatch.setenv("VAPI_API_KEY", "system-fagi-key")
    monkeypatch.setattr(mb, "_project_organization_id", lambda pid: "org-1")
    monkeypatch.setattr(
        "tracer.utils.vapi_recording.VapiRecordingService.get_api_key_for_project",
        staticmethod(lambda pid: None),
    )
    checked = []

    def verified(call_id, org_id):
        checked.append((call_id, org_id))
        return True

    monkeypatch.setattr(mb, "_call_verified_in_org", verified)
    assert mb._api_key_for_attributes({}, "p1", "call-1") == "system-fagi-key"
    assert checked == [("call-1", "org-1")]


def test_api_key_for_attributes_never_falls_back_to_system_for_unverified_call(
    monkeypatch,
):
    from tfc.temporal.backfill import minimal_backfill as mb

    monkeypatch.setenv("VAPI_API_KEY", "system-fagi-key")
    monkeypatch.setattr(mb, "_project_organization_id", lambda pid: "org-1")
    monkeypatch.setattr(
        "tracer.utils.vapi_recording.VapiRecordingService.get_api_key_for_project",
        staticmethod(lambda pid: None),
    )
    monkeypatch.setattr(mb, "_call_verified_in_org", lambda call_id, org_id: False)
    assert mb._api_key_for_attributes({}, "p1", "call-1") is None
    assert mb._api_key_for_attributes({}, "p1", None) is None


def test_api_key_for_attributes_without_project_org_returns_none(monkeypatch):
    from tfc.temporal.backfill import minimal_backfill as mb

    monkeypatch.setenv("VAPI_API_KEY", "system-fagi-key")
    monkeypatch.setattr(mb, "_project_organization_id", lambda pid: None)

    def boom(*_args, **_kwargs):
        raise AssertionError("no key lookup without an owning organization")

    monkeypatch.setattr(
        "tracer.utils.vapi_recording.VapiRecordingService.get_api_key_for_project",
        staticmethod(boom),
    )
    monkeypatch.setattr(mb, "_call_verified_in_org", boom)
    assert mb._api_key_for_attributes({}, "p1", "call-1") is None


def test_api_key_for_attributes_outbound_agent_is_org_scoped(monkeypatch):
    from tfc.temporal.backfill import minimal_backfill as mb

    monkeypatch.setenv("VAPI_API_KEY", "system-fagi-key")
    monkeypatch.setattr(mb, "_project_organization_id", lambda pid: "org-1")
    seen = []

    def org_agent(agent_id, org_id):
        seen.append((agent_id, org_id))
        return "agent-key"

    monkeypatch.setattr(mb, "_org_agent_api_key", org_agent)

    def unscoped(_aid):
        raise AssertionError("span agent ids must not use the unscoped lookup")

    monkeypatch.setattr(
        "tracer.utils.vapi_recording.VapiRecordingService.get_api_key_for_agent_definition",
        staticmethod(unscoped),
    )
    attrs = {"call.direction": "outbound", "agent.id": "agent-9"}
    assert mb._api_key_for_attributes(attrs, "p1", "call-1") == "agent-key"
    assert seen == [("agent-9", "org-1")]


def test_stored_resolves_existing_webm_without_restat(monkeypatch):
    from simulate.temporal.utils import async_storage as storage_helpers
    from tracer.utils.vapi_recording import VapiRecordingService

    base = "call-recordings/p/vapi/call-1/mono_combined"
    webm_url = "https://fi-content-dev.s3.amazonaws.com/" + base + ".webm"

    monkeypatch.setattr(
        storage_helpers,
        "_existing_rehosted_audio",
        lambda object_key_base: (webm_url, 12),
    )
    monkeypatch.setattr(
        storage_helpers,
        "_rehost_object_key_base",
        lambda call_id, kind, project_id, provider: base,
    )
    monkeypatch.setattr(
        storage_helpers,
        "_rehost_object_key",
        lambda object_key_base, extension: f"{object_key_base}.{extension}",
    )

    class Storage:
        def stat_object(self, bucket, key):
            # Final HEAD validation only — no extension probe loop.
            assert key.endswith(".webm")
            return SimpleNamespace(size=12, content_type="audio/webm")

    monkeypatch.setattr(
        "tfc.utils.storage_client.get_storage_client", lambda: Storage()
    )
    monkeypatch.setattr(
        "tfc.settings.settings.UPLOAD_BUCKET_NAME", "fi-content-dev", raising=False
    )
    monkeypatch.setattr(
        VapiRecordingService, "is_fagi_s3_url", staticmethod(lambda url: True)
    )

    url = _stored(
        "p", "call-1", "mono_combined", "https://storage.vapi.ai/old.wav", None
    )
    assert url == webm_url


def test_stored_reuses_carried_audio_ext_without_redetection(monkeypatch):
    from simulate.temporal.utils import async_storage as storage_helpers
    from tracer.utils.vapi_recording import VapiRecordingService

    base = "call-recordings/p/vapi/call-1/mono_combined"
    detected = {"n": 0}

    monkeypatch.setattr(
        storage_helpers, "_existing_rehosted_audio", lambda object_key_base: None
    )
    monkeypatch.setattr(
        storage_helpers,
        "_rehost_object_key_base",
        lambda call_id, kind, project_id, provider: base,
    )
    monkeypatch.setattr(
        storage_helpers,
        "_rehost_object_key",
        lambda object_key_base, extension: f"{object_key_base}.{extension}",
    )

    def boom_detect(content):
        detected["n"] += 1
        raise AssertionError("must not re-detect when audio_ext is carried")

    monkeypatch.setattr(storage_helpers, "_detected_audio_extension", boom_detect)
    monkeypatch.setattr(
        "tfc.utils.storage.upload_audio_to_s3",
        lambda payload, object_key=None: (
            f"https://fi-content-dev.s3.amazonaws.com/{object_key}"
        ),
    )

    class Storage:
        def stat_object(self, bucket, key):
            return SimpleNamespace(size=12, content_type="audio/aac")

    monkeypatch.setattr(
        "tfc.utils.storage_client.get_storage_client", lambda: Storage()
    )
    monkeypatch.setattr(
        "tfc.settings.settings.UPLOAD_BUCKET_NAME", "fi-content-dev", raising=False
    )
    monkeypatch.setattr(
        VapiRecordingService, "is_fagi_s3_url", staticmethod(lambda url: True)
    )

    url = _stored(
        "p",
        "call-1",
        "mono_combined",
        "https://storage.vapi.ai/old.wav",
        b"aac-bytes",
        audio_ext="aac",
    )
    assert url.endswith(".aac")
    assert detected["n"] == 0


def test_run_worker_rejects_backfill_multi_slot():
    import asyncio

    from tfc.temporal.common.worker import run_worker

    with pytest.raises(ValueError, match="max_concurrent_activities=1"):
        asyncio.run(
            run_worker("backfill", max_concurrent_activities=2, skip_otel_init=True)
        )


def test_simulation_activity_skips_bad_artifact_and_continues(monkeypatch):
    from tfc.temporal.backfill import minimal_backfill as mb

    class Row:
        pk = "row-1"
        provider_call_data = {
            "vapi": {
                "id": "call-1",
                "artifact": {
                    "recording": {
                        "mono": {
                            "combinedUrl": "https://storage.vapi.ai/a.wav",
                            "customerUrl": "https://storage.vapi.ai/b.wav",
                        }
                    }
                },
            }
        }
        recording_url = None
        stereo_recording_url = None
        service_provider_call_id = "call-1"

    row = Row()

    monkeypatch.setattr("django.db.close_old_connections", lambda: None)
    monkeypatch.setattr(
        mb,
        "_pg_rows",
        lambda inp: (
            [row],
            {
                "ce_cursor_time": None,
                "ce_cursor_id": None,
                "snap_cursor_time": None,
                "snap_cursor_id": None,
            },
        ),
    )
    monkeypatch.setattr(mb, "_project_id", lambda r: "proj-1")
    monkeypatch.setattr(
        "simulate.temporal.utils.async_storage._existing_rehosted_audio",
        lambda base: None,
    )
    monkeypatch.setattr(
        "simulate.temporal.utils.async_storage._rehost_object_key_base",
        lambda *a, **k: "base",
    )

    def fake_download(url, call_id, kind, api_key_provider=None):
        if kind == "mono_combined":
            raise RuntimeError("bad-audio")
        return b"ok-bytes", "wav"

    monkeypatch.setattr(mb, "_download", fake_download)
    monkeypatch.setattr(
        mb,
        "_stored",
        lambda project_id, call_id, kind, original, audio, audio_ext=None: (
            f"https://fi-content.s3.amazonaws.com/{kind}.wav"
        ),
    )
    updated = []

    def fake_update(row_obj, kind, old, new):
        updated.append(kind)
        return True

    monkeypatch.setattr(mb, "_update_pg", fake_update)
    # activity.heartbeat is no-op outside worker
    monkeypatch.setattr(mb.activity, "heartbeat", lambda *a, **k: None)

    out = mb.vapi_simulation_backfill_batch(
        mb.VapiBackfillInput(source="simulation", batch_size=10, limit=10)
    )
    assert out.processed == 1
    assert out.fatal == 1
    assert out.changed == 1
    assert updated == ["mono_customer"]
    assert any("bad-audio" in e for e in out.errors)


def test_get_all_queues_excludes_backfill(monkeypatch):
    from tfc.temporal.common import registry as reg

    monkeypatch.setattr(reg, "_ensure_workflows_registered", lambda: None)
    monkeypatch.setattr(reg, "_ensure_activities_registered", lambda: None)
    monkeypatch.setattr(
        reg,
        "_workflow_registry",
        {"default": [object], "backfill": [object]},
    )
    monkeypatch.setattr(
        reg,
        "_activity_registry",
        {"tasks_s": [object], "backfill": [object]},
    )
    queues = reg.get_all_queues()
    assert "backfill" not in queues
    assert "default" in queues
    assert "tasks_s" in queues


def test_simulation_activity_heartbeats_per_artifact(monkeypatch):
    from tfc.temporal.backfill import minimal_backfill as mb

    class Row:
        pk = "row-1"
        provider_call_data = {
            "vapi": {
                "id": "call-1",
                "artifact": {
                    "recording": {
                        "mono": {
                            "combinedUrl": "https://storage.vapi.ai/a.wav",
                            "customerUrl": "https://storage.vapi.ai/b.wav",
                        }
                    }
                },
            }
        }
        recording_url = None
        stereo_recording_url = None
        service_provider_call_id = "call-1"

    row = Row()
    events: list[tuple[str, object]] = []

    monkeypatch.setattr("django.db.close_old_connections", lambda: None)
    monkeypatch.setattr(
        mb,
        "_pg_rows",
        lambda inp: (
            [row],
            {
                "ce_cursor_time": None,
                "ce_cursor_id": None,
                "snap_cursor_time": None,
                "snap_cursor_id": None,
            },
        ),
    )
    monkeypatch.setattr(mb, "_project_id", lambda r: "proj-1")
    monkeypatch.setattr(
        "simulate.temporal.utils.async_storage._existing_rehosted_audio",
        lambda base: None,
    )
    monkeypatch.setattr(
        "simulate.temporal.utils.async_storage._rehost_object_key_base",
        lambda *a, **k: "base",
    )

    def download(url, call_id, kind, api_key_provider=None):
        events.append(("download", kind))
        return b"ok", "wav"

    def stored(project_id, call_id, kind, original, audio, audio_ext=None):
        events.append(("stored", kind))
        return f"https://fi-content.s3.amazonaws.com/{kind}.wav"

    monkeypatch.setattr(mb, "_download", download)
    monkeypatch.setattr(mb, "_stored", stored)
    monkeypatch.setattr(mb, "_update_pg", lambda *a, **k: True)
    monkeypatch.setattr(
        mb.activity,
        "heartbeat",
        lambda *args, **kwargs: events.append(("heartbeat", args)),
    )

    out = mb.vapi_simulation_backfill_batch(
        mb.VapiBackfillInput(source="simulation", batch_size=10, limit=10)
    )
    assert out.processed == 1
    assert out.changed == 2
    assert [event for event, _ in events] == [
        "heartbeat",
        "download",
        "stored",
        "heartbeat",
        "heartbeat",
        "download",
        "stored",
        "heartbeat",
        "heartbeat",
    ]
    assert [value for event, value in events if event == "download"] == [
        "mono_combined",
        "mono_customer",
    ]
    assert [value for event, value in events if event == "stored"] == [
        "mono_combined",
        "mono_customer",
    ]


def test_proof_rows_uses_prewhere_and_scan_settings(monkeypatch):
    captured = {}
    key = span_key()

    class FakeCH:
        def execute(self, query, params=None, settings=None):
            captured["query"] = query
            captured["params"] = params
            captured["settings"] = settings
            return [("s1", {"recording_url": "old"}, 1, "{}", 111, *key.identity)]

    monkeypatch.setattr(
        "tfc.temporal.backfill.minimal_backfill._ch_scan_settings",
        lambda: {"max_memory_usage": 123, "max_threads": 1, "max_execution_time": 30},
    )
    rows = _proof_rows(
        FakeCH(),
        stored=["id", "attrs_string", "attributes_extra", "_version", "name"],
        active="attrs_string",
        extra="attributes_extra",
        version_col="_version",
        project_id="p1",
        keys=[key],
    )
    assert key.identity in rows
    assert "PREWHERE project_id=%(project)s AND" in captured["query"]
    assert captured["settings"]["max_memory_usage"] == 123
    # Only the rows' own days, hours and ids are read.
    assert captured["params"] == {
        "project": "p1",
        "days": ("2026-01-02",),
        "hours": ("2026-01-02 03:00:00",),
        "types": ("conversation",),
        "services": ("svc",),
        "traces": ("trace-1",),
        "ids": ("s1",),
    }


OLD_URL = "https://storage.vapi.ai/call.wav"
NEW_URL = "https://fi-content.s3.amazonaws.com/mono_combined.wav"


class FakeSpans:
    """Answers the observability activities' statements from the rows it holds.

    ``rows`` maps an identity to ``[version, attrs, extra]`` of its live row.
    ``pages`` holds what each page scan returns, in turn. ``before_write`` runs as
    the rewrite starts; with ``lose_writes`` the rewrite then writes nothing.
    """

    def __init__(self):
        self.rows: dict[tuple[str, ...], list[Any]] = {}
        self.pages: list[list[VapiSpanKey]] = []
        self.days = ["2026-01-02"]
        self.statements: list[tuple[str, Any, Any]] = []
        self.patches: list[tuple[Any, ...]] = []
        self.other_hash = 111
        self.before_write: Any = lambda: None
        self.lose_writes = False

    def add(self, key, attrs=None, extra="{}"):
        attrs = attrs or {"recording_url": OLD_URL, "vapi.call_id": "call-1"}
        self.rows[key.identity] = [key.version, attrs, extra]
        return key

    def sent(self, text):
        return [statement for statement in self.statements if text in statement[0]]

    @contextmanager
    def connection(self):
        yield self

    def execute(self, query, params=None, settings=None, external_tables=None):
        self.statements.append((query, params, settings))
        if "system.tables" in query:
            return [("ReplacingMergeTree", SPANS_SORT_KEY)]
        if "system.columns" in query:
            names = "id project_id attrs_string attributes_extra _version name"
            return [(name,) for name in names.split()]
        if "system.mutations" in query:
            return [(0,)]
        if "system.merges" in query:
            return [(0, 0)]
        if "GROUP BY day" in query:
            return [(day,) for day in self.days]
        if "ORDER BY start_time DESC" in query:
            page = self.pages.pop(0) if self.pages else []
            return [(*key.identity, key.version) for key in page]
        if query.startswith("INSERT INTO spans"):
            self.before_write()
            (table,) = external_tables
            for patch in table["data"]:
                *identity, version, patch_map, extra, extra_changed = patch
                self.patches.append(patch)
                row = self.rows.get(tuple(identity))
                if row and row[0] == version and not self.lose_writes:
                    row[0] = version + 1
                    row[1] = {**row[1], **patch_map}
                    row[2] = extra if extra_changed else row[2]
            return []
        if "other_hash" in query:
            return [
                (identity[-1], attrs, version, extra, self.other_hash, *identity)
                for identity, (version, attrs, extra) in self.rows.items()
            ]
        if "attrs_string" in query:
            return [
                (*identity, version, "proj-1", attrs, extra)
                for identity, (version, attrs, extra) in self.rows.items()
            ]
        return [(*identity, row[0]) for identity, row in self.rows.items()]


def _observability_batch_input(**values):
    return VapiBackfillInput(source="observability", project_id="proj-1", **values)


@pytest.fixture
def spans(monkeypatch):
    """The observability activities on ``FakeSpans``, with storage stubbed out."""
    from tfc.temporal.backfill import minimal_backfill as mb

    fake = FakeSpans()
    monkeypatch.setattr(
        "tracer.services.clickhouse.client.get_clickhouse_client", lambda: fake
    )
    monkeypatch.setattr(
        mb,
        "_ch_shape",
        lambda ch: (
            "attrs_string",
            "attributes_extra",
            "Map(String, String)",
            "_version",
            "is_deleted",
        ),
    )
    monkeypatch.setattr(
        "simulate.temporal.utils.async_storage._existing_rehosted_audio",
        lambda base: None,
    )
    monkeypatch.setattr(
        "simulate.temporal.utils.async_storage._rehost_object_key_base",
        lambda *a, **k: "base",
    )
    monkeypatch.setattr(
        mb,
        "_download",
        lambda url, call_id, kind, api_key_provider=None: (b"ok", "wav"),
    )
    monkeypatch.setattr(
        mb,
        "_stored",
        lambda project_id, call_id, kind, original, audio, audio_ext=None: NEW_URL,
    )
    monkeypatch.setattr(mb.activity, "heartbeat", lambda *a, **k: None)
    return fake


def test_batch_rewrites_rows_with_patches_sent_with_the_statement(spans):
    from tfc.temporal.backfill import minimal_backfill as mb

    key = spans.add(
        span_key("span-1", version=7),
        attrs={"recording_url": OLD_URL, "vapi.call_id": "call-1", "keep": "yes"},
        extra=f'{{"recording":{{"combinedUrl":"{OLD_URL}"}},"note":"keep"}}',
    )
    page = VapiSpanPage(
        keys=[key], result=mb.VapiBackfillResult(done=False, ch_scan_phase="extra")
    )
    out = mb.vapi_observability_backfill_batch(_observability_batch_input(), page)

    assert (out.processed, out.changed, out.skipped, out.fatal) == (1, 1, 0, 0)
    # The page decides where the run goes next.
    assert (out.done, out.ch_scan_phase) == (False, "extra")
    ((statement, _params, _settings),) = spans.sent("INSERT INTO spans")
    assert "mapUpdate(s.attrs_string, m.patch_map)" in statement
    assert "m.read_version + 1" in statement
    assert "s._version=m.read_version" in statement
    (patch,) = spans.patches
    assert patch == (
        *key.identity,
        7,
        {"recording_url": NEW_URL},
        f'{{"recording":{{"combinedUrl":"{NEW_URL}"}},"note":"keep"}}',
        1,
    )
    # Reads and one insert into spans: nothing is created that would need cleanup.
    assert all(
        query.startswith(("SELECT ", "INSERT INTO spans "))
        for query, _, _ in spans.statements
    )


def test_every_spans_statement_is_capped(spans):
    from tfc.temporal.backfill import minimal_backfill as mb

    spans.pages = [[]]
    key = spans.add(span_key("span-1", version=7))
    mb.vapi_observability_backfill_page(_observability_batch_input())
    mb.vapi_observability_backfill_batch(
        _observability_batch_input(proof_gate=1), VapiSpanPage(keys=[key])
    )
    on_spans = [
        (query, settings)
        for query, _params, settings in spans.statements
        if "system." not in query
    ]
    assert any(query.startswith("INSERT INTO spans") for query, _ in on_spans)
    for query, settings in on_spans:
        for cap in ("max_memory_usage", "max_threads", "max_execution_time"):
            assert (settings or {}).get(cap), f"{cap} missing on: {query}"
        # FINAL must see a newer deleted row, whatever the server profile says.
        assert settings["use_skip_indexes_if_final"] == 0


def test_repeated_batch_counts_its_rows_and_writes_them_once(spans):
    from tfc.temporal.backfill import minimal_backfill as mb

    page = VapiSpanPage(keys=[spans.add(span_key("span-1", version=7))])
    spans.add(span_key("span-2", version=7))
    inp = _observability_batch_input()
    first = mb.vapi_observability_backfill_batch(inp, page)
    again = mb.vapi_observability_backfill_batch(inp, page)
    assert (first.processed, first.changed) == (1, 1)
    assert (again.processed, again.changed) == (1, 1)
    assert [patch[4] for patch in spans.patches] == ["span-1"]


@pytest.mark.parametrize("change", ["updated", "deleted"])
@pytest.mark.parametrize("when", ["before the read", "before the write"])
def test_row_changed_since_its_page_is_left_alone(spans, change, when):
    from tfc.temporal.backfill import minimal_backfill as mb

    key = spans.add(span_key("span-1", version=7))
    other = spans.add(span_key("span-2", version=7))

    def apply_change():
        if change == "deleted":
            del spans.rows[key.identity]
        else:
            spans.rows[key.identity][0] = 9

    if when == "before the read":
        apply_change()
    else:
        spans.before_write = apply_change
    out = mb.vapi_observability_backfill_batch(
        _observability_batch_input(), VapiSpanPage(keys=[key, other])
    )
    assert (out.processed, out.changed, out.skipped, out.fatal) == (2, 1, 1, 0)
    assert out.errors == [
        "span:span-1: updated or deleted since it was read; left as it is"
    ]


def test_row_stamped_ahead_of_the_clock_is_left_alone(spans):
    from tfc.temporal.backfill import minimal_backfill as mb

    # The next delete of this row is stamped version + 1, which must stay free.
    key = spans.add(span_key("span-1", version=time.time_ns() + 10**15))
    out = mb.vapi_observability_backfill_batch(
        _observability_batch_input(), VapiSpanPage(keys=[key])
    )
    assert (out.processed, out.changed, out.skipped) == (1, 0, 1)
    assert spans.patches == []


def test_unwritten_rows_fail_the_batch(spans):
    from tfc.temporal.backfill import minimal_backfill as mb

    key = spans.add(span_key("span-1", version=7))
    spans.lose_writes = True
    with pytest.raises(RuntimeError, match="wrote 0 of 1 rows"):
        mb.vapi_observability_backfill_batch(
            _observability_batch_input(), VapiSpanPage(keys=[key])
        )


def test_proof_gate_failure_after_writing_is_final(spans):
    from temporalio.exceptions import ApplicationError

    from tfc.temporal.backfill import minimal_backfill as mb

    page = VapiSpanPage(keys=[spans.add(span_key("span-1", version=7))])
    inp = _observability_batch_input(proof_gate=1)
    spans.before_write = lambda: setattr(spans, "other_hash", 999)
    with pytest.raises(ApplicationError, match="unrelated wide columns") as failed:
        mb.vapi_observability_backfill_batch(inp, page)
    assert failed.value.non_retryable
    # A repeat, for example after a lost worker, cannot turn it into a pass.
    with pytest.raises(ApplicationError, match="did not verify") as repeated:
        mb.vapi_observability_backfill_batch(inp, page)
    assert repeated.value.non_retryable


def test_page_survives_the_workflow_history():
    from temporalio.converter import DataConverter

    from tfc.temporal.backfill import minimal_backfill as mb

    page = VapiSpanPage(
        keys=[span_key("a", version=1_767_323_045_123_456_789)],
        result=mb.VapiBackfillResult(done=False, cursor_day="2026-01-02"),
    )
    converter = DataConverter.default.payload_converter
    payloads = converter.to_payloads([page])
    assert converter.from_payloads(payloads, [VapiSpanPage]) == [page]


def test_next_page_binds_the_cursor_as_datetime64_text(spans):
    from tfc.temporal.backfill import minimal_backfill as mb

    keys = [span_key("b"), span_key("a")]
    spans.pages = [keys, []]
    inp = _observability_batch_input(batch_size=2)
    page = mb.vapi_observability_backfill_page(inp)
    assert page.keys == keys
    assert (page.result.done, page.result.ch_scan_phase) == (False, "map")

    mb.vapi_observability_backfill_page(
        _observability_batch_input(batch_size=2, **mb._cursors(page.result))
    )
    query, params, _ = spans.sent("ORDER BY start_time DESC")[1]
    assert "toDateTime64(%(time)s, 6, 'UTC')" in query
    assert params["time"] == "2026-01-02 03:04:05.000006"
    # The whole identity: rows that share a span id are not skipped.
    assert (params["trace"], params["id"]) == ("trace-1", "a")
    assert (params["type"], params["service"]) == ("conversation", "svc")


@pytest.mark.parametrize(
    "values, expected",
    [
        ({"batch_size": 100, "limit": 5, "processed": 3}, 2),
        ({"batch_size": 10, "limit": 50, "processed": 3}, 10),
        ({"batch_size": 5000}, 100),
    ],
)
def test_page_never_exceeds_the_limit(spans, values, expected):
    from tfc.temporal.backfill import minimal_backfill as mb

    mb.vapi_observability_backfill_page(_observability_batch_input(**values))
    _query, params, _ = spans.sent("ORDER BY start_time DESC")[0]
    assert params["limit"] == expected


def test_page_at_the_limit_reads_nothing(spans):
    from tfc.temporal.backfill import minimal_backfill as mb

    page = mb.vapi_observability_backfill_page(
        _observability_batch_input(limit=5, processed=5)
    )
    assert page.keys == [] and page.result.done
    assert spans.statements == []


def test_extra_phase_walks_the_days_newest_first(spans):
    from tfc.temporal.backfill import minimal_backfill as mb

    newer = span_key("newer", start_time="2026-01-03 00:00:00.000000")
    older = span_key("older")
    spans.days = ["2026-01-04", "2026-01-03", "2026-01-02"]
    # Map scan, then one scan a day until a day has rows.
    spans.pages = [[], [], [newer], [older]]
    first = mb.vapi_observability_backfill_page(_observability_batch_input())
    assert first.keys == [newer]
    assert (first.result.done, first.result.cursor_day) == (False, "2026-01-02")

    last = mb.vapi_observability_backfill_page(
        _observability_batch_input(**mb._cursors(first.result))
    )
    assert last.keys == [older]
    assert last.result.done


def test_long_walk_over_empty_days_goes_on_in_the_next_page(spans, monkeypatch):
    from tfc.temporal.backfill import minimal_backfill as mb

    older = span_key("older")
    spans.days = ["2026-01-04", "2026-01-03", "2026-01-02"]
    spans.pages = [[], [], [], [older]]
    monkeypatch.setattr(mb, "PAGE_SCAN_SECONDS", 0.0)
    inp = _observability_batch_input()
    walked = []
    for _ in range(3):
        page = mb.vapi_observability_backfill_page(inp)
        walked.append((page.keys, page.result.done, page.result.cursor_day))
        inp = _observability_batch_input(**mb._cursors(page.result))
    assert walked == [
        ([], False, "2026-01-03"),
        ([], False, "2026-01-02"),
        ([older], True, None),
    ]


class _FakeWorkflowRuntime:
    """Stands in for the Temporal workflow APIs that VapiMinimalBackfillWorkflow.run calls.

    ``page`` is what the page activity returns. ``batch`` is what the batch activity
    does: an exception to raise or a result to return. Every activity call is
    recorded as its Temporal name and arguments.
    """

    def __init__(self, batch, continue_as_new_suggested=False):
        import datetime as dt

        from tfc.temporal.backfill import minimal_backfill as mb

        self.mb = mb
        self.page = VapiSpanPage(keys=[span_key()])
        self.batch = batch
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.now = dt.datetime(2026, 12, 21, tzinfo=dt.UTC)
        self.continue_as_new_suggested = continue_as_new_suggested
        self.continued_with: list[VapiBackfillInput] = []

    @property
    def names(self):
        return [name for name, _args in self.calls]

    def install(self, monkeypatch):
        wf = self.mb.workflow

        async def execute_activity(fn, *args, **kwargs):
            name = getattr(fn, "__temporal_activity_definition", None)
            self.calls.append(
                (name.name if name else fn.__name__, args or tuple(kwargs["args"]))
            )
            if fn is self.mb.vapi_observability_backfill_page:
                return self.page
            if isinstance(self.batch, BaseException):
                raise self.batch
            return self.batch

        async def wait_condition(fn, **kwargs):
            return None

        from temporalio.workflow import ContinueAsNewError

        class _ContinueAsNew(ContinueAsNewError):
            # The SDK refuses to build its own class outside a workflow.
            pass

        def continue_as_new(*args, **kwargs):
            self.continued_with.extend(args)
            raise _ContinueAsNew()

        info = SimpleNamespace(
            is_continue_as_new_suggested=lambda: self.continue_as_new_suggested
        )
        monkeypatch.setattr(wf, "execute_activity", execute_activity)
        monkeypatch.setattr(wf, "wait_condition", wait_condition)
        monkeypatch.setattr(wf, "now", lambda: self.now)
        monkeypatch.setattr(wf, "info", lambda: info)
        monkeypatch.setattr(wf, "continue_as_new", continue_as_new)
        return self


def _observability_input():
    return VapiBackfillInput(source="observability", run_id="run1", shard=2)


@pytest.mark.asyncio
async def test_batch_works_on_the_page_in_the_workflow_history(monkeypatch):
    from tfc.temporal.backfill import minimal_backfill as mb

    done = mb.VapiBackfillResult(processed=1, changed=1, done=True)
    runtime = _FakeWorkflowRuntime(done).install(monkeypatch)
    inp = _observability_input()
    result = await VapiMinimalBackfillWorkflow().run(inp)
    assert (result.processed, result.changed) == (1, 1)
    assert runtime.calls == [
        ("vapi-observability-backfill-page", (inp,)),
        ("vapi-observability-backfill-batch", (inp, runtime.page)),
    ]


@pytest.mark.asyncio
async def test_empty_page_ends_the_run_without_a_batch(monkeypatch):
    from tfc.temporal.backfill import minimal_backfill as mb

    runtime = _FakeWorkflowRuntime(AssertionError("no rows to work on"))
    runtime.page = VapiSpanPage(result=mb.VapiBackfillResult(done=True))
    runtime.install(monkeypatch)
    result = await VapiMinimalBackfillWorkflow().run(_observability_input())
    assert result.processed == 0
    assert runtime.names == ["vapi-observability-backfill-page"]


@pytest.mark.asyncio
async def test_slow_page_of_empty_days_does_not_pause_the_run(monkeypatch):
    import datetime as dt

    from tfc.temporal.backfill import minimal_backfill as mb

    runtime = _FakeWorkflowRuntime(AssertionError("no rows to work on"))
    runtime.install(monkeypatch)
    pages = [
        VapiSpanPage(result=mb.VapiBackfillResult(done=False, cursor_day="2026-01-02")),
        VapiSpanPage(result=mb.VapiBackfillResult(done=True)),
    ]
    seen_days: list[str | None] = []

    async def slow_page(fn, state, **options):
        runtime.now += dt.timedelta(minutes=10)
        seen_days.append(state.cursor_day)
        return pages.pop(0)

    monkeypatch.setattr(mb.workflow, "execute_activity", slow_page)
    flow = VapiMinimalBackfillWorkflow()
    inp = _observability_input()
    inp.min_records_per_second = 1.0
    result = await flow.run(inp)
    assert seen_days == [None, "2026-01-02"]
    assert (result.processed, flow.paused) == (0, False)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source, limit, attempts",
    [("simulation", 5, 1), ("simulation", None, 5), ("observability", 5, 5)],
)
async def test_repeated_batch_cannot_pass_the_limit(
    monkeypatch, source, limit, attempts
):
    from tfc.temporal.backfill import minimal_backfill as mb

    # A simulation batch picks its own rows; an observability one is given a page.
    done = mb.VapiBackfillResult(processed=1, done=True)
    runtime = _FakeWorkflowRuntime(done).install(monkeypatch)
    recorded = mb.workflow.execute_activity
    allowed: list[int] = []

    async def execute_activity(fn, *args, **options):
        allowed.append(options["retry_policy"].maximum_attempts)
        return await recorded(fn, *args, **options)

    monkeypatch.setattr(mb.workflow, "execute_activity", execute_activity)
    await VapiMinimalBackfillWorkflow().run(
        VapiBackfillInput(source=source, limit=limit)
    )
    assert set(allowed) == {attempts}
    assert len(allowed) == len(runtime.names)


@pytest.mark.asyncio
async def test_proof_gate_does_not_pass_on_a_skipped_row(monkeypatch):
    from temporalio.exceptions import ApplicationError

    from tfc.temporal.backfill import minimal_backfill as mb

    done = mb.VapiBackfillResult(processed=10, changed=9, skipped=1, done=True)
    _FakeWorkflowRuntime(done).install(monkeypatch)
    inp = _observability_input()
    inp.proof_gate = 10
    with pytest.raises(ApplicationError, match="skipped=1"):
        await VapiMinimalBackfillWorkflow().run(inp)


@pytest.mark.asyncio
async def test_failed_batch_ends_the_run_with_its_own_error(monkeypatch):
    from temporalio.exceptions import ApplicationError

    batch_error = ApplicationError("batch failed")
    runtime = _FakeWorkflowRuntime(batch_error).install(monkeypatch)
    with pytest.raises(ApplicationError) as raised:
        await VapiMinimalBackfillWorkflow().run(_observability_input())
    assert raised.value is batch_error
    assert runtime.names == [
        "vapi-observability-backfill-page",
        "vapi-observability-backfill-batch",
    ]


@pytest.mark.asyncio
async def test_continue_as_new_carries_the_whole_cursor(monkeypatch):
    from tfc.temporal.backfill import minimal_backfill as mb

    cursor: dict[str, Any] = {
        "cursor_time": "2026-01-02 03:04:05.000006",
        "cursor_trace_id": "trace-1",
        "cursor_id": "s1",
        "cursor_type": "conversation",
        "cursor_service": "svc",
        "ch_scan_phase": "extra",
        "cursor_day": "2026-01-02",
    }
    not_done = mb.VapiBackfillResult(processed=1, done=False, **cursor)
    runtime = _FakeWorkflowRuntime(not_done, continue_as_new_suggested=True).install(
        monkeypatch
    )
    with pytest.raises(mb.workflow.ContinueAsNewError):
        await VapiMinimalBackfillWorkflow().run(_observability_input())
    (state,) = runtime.continued_with
    assert {name: getattr(state, name) for name in cursor} == cursor
    assert (state.processed, state.batch_seq) == (1, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes, message",
    [
        ({"proof_gate": 10}, "Proof gate failed"),
        ({"source": "unknown"}, "invalid source"),
    ],
)
async def test_run_ends_as_failed(monkeypatch, changes, message):
    """Temporal fails a run only for its own error types; any other exception in
    workflow code is a task failure, which it repeats while the run stays open."""
    from temporalio.exceptions import ApplicationError

    from tfc.temporal.backfill import minimal_backfill as mb

    done = mb.VapiBackfillResult(processed=3, done=True)
    _FakeWorkflowRuntime(done).install(monkeypatch)
    inp = _observability_input()
    for name, value in changes.items():
        setattr(inp, name, value)
    with pytest.raises(ApplicationError, match=message) as raised:
        await VapiMinimalBackfillWorkflow().run(inp)
    assert raised.value.non_retryable
