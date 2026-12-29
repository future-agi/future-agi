"""Compare session behavior on isolated, synthetic ClickHouse and Postgres rows."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

# Cycle-breaker — same rationale as the sibling test_trace_session_ch_query /
# test_eval_task_runtime (importing model_hub.tasks first avoids an app-loading
# import cycle when the reader's lazy model import fires).
import model_hub.tasks  # noqa: F401, E402
from tracer.tests.owned_session_db import (  # noqa: F401
    owned_session_db,
    test_owned_session_create_guard,
    test_owned_session_database_guard,
    test_owned_session_database_url_guard,
    test_owned_session_drop_leftover_guard,
    test_owned_session_fixture_clickhouse_identity_guard,
    test_owned_session_fixture_postgres_identity_guard,
    test_owned_session_fixture_target_guard,
    test_owned_session_name_pattern_guard,
    test_owned_session_postgres_guard,
    test_owned_session_preflight_guard,
    test_owned_session_preflight_legacy_ch_guard,
    test_owned_session_preflight_settings_module_guard,
    test_owned_session_refuses_connection_overrides,
    test_owned_session_refuses_each_ch_url_override,
    test_preexisting_session_database_is_not_adopted,
)
from tracer.tests.owned_session_history import (
    BASELINE_REMAP,
    BASELINE_SPANS,
    BASELINE_TRACE_SESSIONS,
    HIST_EXTERNAL,
    HIST_OLD_ID,
    HIST_PROJECT_ID,
    owned_history,  # noqa: F401
)
from tracer.tests.owned_session_rows import (
    _count,
    _delete_sync,
    _insert_remap,
    _insert_session,
    _insert_span,
)


@pytest.mark.integration
class TestSessionFieldsReader:
    """Compare historical, aliased and new sessions."""

    @pytest.fixture()
    def manufactured(self, owned_history):  # noqa: F811
        """Add alias and new-session cases to the owned historical dataset."""
        from tracer.models.trace_session import TraceSessionOverlay

        client = owned_history

        # --- record + assert clean CH baseline before manufacturing ----------
        assert (
            _count(client, "SELECT count() FROM trace_sessions FINAL")
            == BASELINE_TRACE_SESSIONS
        )
        assert (
            _count(client, "SELECT count() FROM trace_session_id_remap FINAL")
            == BASELINE_REMAP
        )
        assert _count(client, "SELECT count() FROM spans FINAL") == BASELINE_SPANS

        # No overlay rows were seeded.
        overlay_baseline_count = 0  # The seed has no overlays.
        assert TraceSessionOverlay.objects.count() == overlay_baseline_count

        proj = HIST_PROJECT_ID  # the owned project
        version = datetime(2025, 1, 1, 0, 0, 0, tzinfo=UTC)
        first_seen_straddler = datetime(2025, 2, 2, 3, 4, 5, tzinfo=UTC)
        first_seen_netnew = datetime(2025, 3, 3, 6, 7, 8, tzinfo=UTC)

        # Straddler: OLD curated row keyed by old id; remap old→new; the
        # collector's NEW-deterministic-id dual-write row; a span on the new id.
        strad_old = str(uuid.uuid4())
        strad_new = str(uuid.uuid4())
        strad_external = "straddler-external-session"
        # guard: our random ids must not collide with a pre-existing overlay
        assert not TraceSessionOverlay.objects.filter(
            trace_session_id__in=[strad_old, strad_new]
        ).exists()
        _insert_session(client, proj, strad_old, strad_external, first_seen_straddler)
        _insert_remap(client, strad_old, strad_new, version)
        _insert_session(client, proj, strad_new, strad_external, first_seen_straddler)
        _insert_span(client, proj, strad_new)

        # Net-new: deterministic-id curated row only (NO PG row) + span.
        netnew_id = str(uuid.uuid4())
        netnew_external = "netnew-external-session"
        _insert_session(client, proj, netnew_id, netnew_external, first_seen_netnew)
        _insert_span(client, proj, netnew_id)

        # PG overlay: bookmark/rename the straddler on its OLD (survivor) id —
        # the field read must surface it even when the straddler is queried by
        # its NEW id (resolved-id overlay-keying). Net-new + historical get NO
        # overlay row → default bookmarked=False/display_name=None.
        TraceSessionOverlay.objects.create(
            trace_session_id=strad_old,
            project_id=proj,
            bookmarked=True,
            display_name="straddler-renamed",
        )

        ids = {
            "proj": proj,
            "hist_old": HIST_OLD_ID,
            "strad_old": strad_old,
            "strad_new": strad_new,
            "strad_external": strad_external,
            "netnew_id": netnew_id,
            "netnew_external": netnew_external,
        }
        try:
            yield client, ids
        finally:
            # --- teardown → restore seeded CH and PG counts -----------
            # Delete ONLY our overlay row (preserve the pre-existing rows).
            TraceSessionOverlay.objects.filter(trace_session_id=strad_old).delete()
            _delete_sync(
                client,
                "trace_sessions",
                "trace_session_id IN (%(a)s, %(b)s, %(c)s)",
                {"a": strad_old, "b": strad_new, "c": netnew_id},
            )
            _delete_sync(
                client,
                "trace_session_id_remap",
                "old_id = %(o)s",
                {"o": strad_old},
            )
            _delete_sync(
                client,
                "spans",
                "trace_session_id IN (%(b)s, %(c)s)",
                {"b": strad_new, "c": netnew_id},
            )
            # CH baseline restored, exactly.
            assert (
                _count(client, "SELECT count() FROM trace_sessions FINAL")
                == BASELINE_TRACE_SESSIONS
            )
            assert (
                _count(client, "SELECT count() FROM trace_session_id_remap FINAL")
                == BASELINE_REMAP
            )
            assert _count(client, "SELECT count() FROM spans FINAL") == BASELINE_SPANS
            # The synthetic overlay has been removed.
            assert TraceSessionOverlay.objects.count() == overlay_baseline_count
            assert not TraceSessionOverlay.objects.filter(
                trace_session_id=strad_old
            ).exists()

    # ----- session_exists -----------------------------------------------------

    def test_session_exists_all_states(self, manufactured):
        from tracer.services.clickhouse.v2.trace_session_dict_reader import (
            session_exists,
        )

        _client, ids = manufactured
        proj = ids["proj"]

        # historical by its old id
        assert session_exists(proj, ids["hist_old"]) is True
        # straddler by BOTH old and new id (unified via the remap)
        assert session_exists(proj, ids["strad_old"]) is True
        assert session_exists(proj, ids["strad_new"]) is True
        # net-new by its deterministic id (a PG .get would 404)
        assert session_exists(proj, ids["netnew_id"]) is True

        # negatives
        assert session_exists(proj, str(uuid.uuid4())) is False  # random uuid
        assert session_exists(proj, None) is False
        assert session_exists(None, ids["hist_old"]) is False

    def test_session_exists_is_project_scoped(self, manufactured):
        """A session id is globally unique but the existence check must be
        project-scoped — a different project answers False (no cross-tenant leak)."""
        from tracer.services.clickhouse.v2.trace_session_dict_reader import (
            session_exists,
        )

        _client, ids = manufactured
        other_project = str(uuid.uuid4())
        assert session_exists(other_project, ids["netnew_id"]) is False
        assert session_exists(other_project, ids["strad_new"]) is False
        # ...but the real project still answers True.
        assert session_exists(ids["proj"], ids["netnew_id"]) is True

    # ----- resolve_session_fields --------------------------------------------

    def test_resolve_fields_historical_matches_curated(self, manufactured):
        from tracer.services.clickhouse.v2.trace_session_dict_reader import (
            resolve_session_fields,
        )

        _client, ids = manufactured
        out = resolve_session_fields([ids["hist_old"]])
        assert ids["hist_old"] in out
        rec = out[ids["hist_old"]]
        assert rec["external_session_id"] == HIST_EXTERNAL
        assert rec["first_seen"] is not None
        # no overlay row on the baseline session → default
        assert rec["bookmarked"] is False
        assert rec["display_name"] is None

    def test_resolve_fields_straddler_unified_by_old_or_new(self, manufactured):
        """ONE unified entity whether queried by old or new id, AND the overlay
        (written on the OLD id) surfaces when queried by the NEW id — the
        resolved-id overlay-keying correctness point."""
        from tracer.services.clickhouse.v2.trace_session_dict_reader import (
            resolve_session_fields,
        )

        _client, ids = manufactured
        out = resolve_session_fields([ids["strad_old"], ids["strad_new"]])

        # both input ids present, each pointing at the SAME logical entity
        assert ids["strad_old"] in out
        assert ids["strad_new"] in out
        by_old = out[ids["strad_old"]]
        by_new = out[ids["strad_new"]]

        for rec in (by_old, by_new):
            assert rec["external_session_id"] == ids["strad_external"]
            assert rec["first_seen"] is not None
            # overlay written on the OLD id resolves for BOTH query ids
            assert rec["bookmarked"] is True
            assert rec["display_name"] == "straddler-renamed"

        # identical curated identity regardless of which id was used
        assert by_old["external_session_id"] == by_new["external_session_id"]
        assert by_old["first_seen"] == by_new["first_seen"]

    def test_resolve_fields_netnew_returns_external_no_overlay(self, manufactured):
        """A net-new session (no PG row — a PG .get would 404) returns its
        external_session_id; with no overlay row → bookmarked=False/display_name=None."""
        from tracer.services.clickhouse.v2.trace_session_dict_reader import (
            resolve_session_fields,
        )

        _client, ids = manufactured
        out = resolve_session_fields([ids["netnew_id"]])
        assert ids["netnew_id"] in out
        rec = out[ids["netnew_id"]]
        assert rec["external_session_id"] == ids["netnew_external"]
        assert rec["first_seen"] is not None
        assert rec["bookmarked"] is False
        assert rec["display_name"] is None

    def test_resolve_fields_missing_id_absent(self, manufactured):
        """A random/unknown id is ABSENT from the result (caller decides 404);
        empty input → empty dict with no CH round-trip."""
        from tracer.services.clickhouse.v2.trace_session_dict_reader import (
            resolve_session_fields,
        )

        _client, _ids = manufactured
        random_id = str(uuid.uuid4())
        out = resolve_session_fields([random_id])
        assert random_id not in out
        assert out == {}
        assert resolve_session_fields([]) == {}
        assert resolve_session_fields([None, ""]) == {}

    def test_resolve_fields_batch_mixed(self, manufactured):
        """One batched call resolves historical + straddler(old&new) + net-new and
        drops an unknown id."""
        from tracer.services.clickhouse.v2.trace_session_dict_reader import (
            resolve_session_fields,
        )

        _client, ids = manufactured
        unknown = str(uuid.uuid4())
        out = resolve_session_fields(
            [
                ids["hist_old"],
                ids["strad_old"],
                ids["strad_new"],
                ids["netnew_id"],
                unknown,
            ]
        )
        assert set(out) == {
            ids["hist_old"],
            ids["strad_old"],
            ids["strad_new"],
            ids["netnew_id"],
        }
        assert unknown not in out
        assert out[ids["hist_old"]]["external_session_id"] == HIST_EXTERNAL
        assert out[ids["netnew_id"]]["external_session_id"] == ids["netnew_external"]
        assert out[ids["strad_new"]]["bookmarked"] is True
