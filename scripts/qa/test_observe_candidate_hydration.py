"""Replay page-content contracts with real public merge/identity helpers.

No database socket or production query is opened by these tests.
"""

from datetime import datetime, timezone
import hashlib
import json
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import observe_candidate_hydration as hydration
import probe_long_text_index_contract_readonly as setup
import replay_observe_filters as replay

PROJECT = "11111111-1111-4111-8111-111111111111"
WHEN = datetime(2026, 9, 1, 12, 30, tzinfo=timezone.utc)
# A deduplicated (items_v1) side: the stored row keeps only a preview, and the
# full text is its literal gaps plus one stored item.
ITEM = '{"role":"user","content":"the full question only the store holds"}'
FULL = '{"messages":[' + ITEM + "]}"
PREVIEW = "[preview]"
SCOPE = "session-scope"
# Written long ago: a missing item is lost content, not replica lag.
WRITTEN = datetime(2020, 1, 1, tzinfo=timezone.utc)


def checksum(text):
    return hashlib.sha256(text.encode("utf-8")).digest()[:16].hex()


class Reader:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    def execute_ch_query(self, sql, params, **kwargs):
        self.calls.append((sql, params))
        return SimpleNamespace(data=next(self.responses))


class HydrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        setup.initialize()  # Disables startup network and ORM connections.

    def row(self, entity):
        row = {
            "project_id": PROJECT,
            "trace_id": "trace",
            "id": "span",
            "start_time": WHEN,
            "observation_type": "SPAN",
            "service_name": "",
            "_version": 3,
        }
        if entity == "traces":
            row.update(
                root_span_id="span",
                _root_service_name="",
                _root_version=3,
                _root_observation_type="SPAN",
                _root_start_hour=WHEN.replace(minute=0),
            )
        return row

    def builder(self, entity):
        from tracer.services.clickhouse.v2.query_builders.span_list import (
            SpanListQueryBuilderV2,
        )
        from tracer.services.clickhouse.v2.query_builders.trace_list import (
            TraceListQueryBuilderV2,
        )

        return (
            SpanListQueryBuilderV2 if entity == "spans" else TraceListQueryBuilderV2
        )(project_id=PROJECT, filters=[])

    def run_page(
        self, entity, content, attributes=None, keys=None, *, items=None, state=None
    ):
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryReadState,
            pinned_read_state,
            trajectory_read_state,
        )

        builder = self.builder(entity)
        row = self.row(entity)
        replies = [content]
        replies += [] if items is None else [items]
        replies += [] if attributes is None else [attributes]
        reader = Reader(replies)
        reader.content_builds = []

        def build_content_query(*args, **kwargs):
            # Whether the pointers were asked for, and the state the content
            # SQL is built under.
            reader.content_builds.append(
                (kwargs.get("include_trajectory"), trajectory_read_state())
            )
            return "SELECT content", {}

        with (
            pinned_read_state(state or TrajectoryReadState.NOT_READY),
            patch.object(
                builder, "build_content_query", side_effect=build_content_query
            ),
            patch.object(
                builder,
                "build_span_attributes_query",
                return_value=("SELECT attributes", {}),
                create=True,
            ),
        ):
            result = hydration.hydrate_page(
                reader,
                builder,
                {"query_complete": True, "table": [row]},
                entity=entity,
                request={"params": {"attribute_keys": json.dumps(keys or [])}},
            )
        return reader, result

    def compacted(self, entity, **changes):
        """The page row's content as stored deduplicated: preview plus pointers."""
        start = FULL.index(ITEM)
        side = {
            "g": [FULL[:start], FULL[start + len(ITEM) :]],
            "r": "m",
            "il": len(FULL),
            "x": checksum(FULL),
        }
        return {
            **self.row(entity),
            "input": PREVIEW,
            "output": "full output",
            "attributes_extra": json.dumps(
                {"k": "v", "__fi_promoted_input_key": "input.value"}
            ),
            "attrs_string": {},
            "attrs_number": {},
            "attrs_bool": {},
            "payload_encoding": "items_v1",
            "payload_envelope": json.dumps({"v": 2, "in": side}),
            "input_item_hashes": [checksum(ITEM)],
            "output_item_hashes": [],
            "tool_def_hashes": [],
            "item_scope_id": SCOPE,
            "created_at": WRITTEN,
            **changes,
        }

    def items(self, content=ITEM):
        return [{"scope_id": SCOPE, "item_hash": checksum(ITEM), "content": content}]

    def test_span_and_trace_content_is_loaded_and_hashed_without_changing_identity(
        self,
    ):
        for entity in ("traces", "spans"):
            with self.subTest(entity=entity):
                content = {
                    **self.row(entity),
                    "input": "full input",
                    "output": "full output",
                    "attrs_string": {"company_id": "0012"},
                    "attrs_number": {"duration": 1.25},
                }
                reader, result = self.run_page(entity, [content])
                self.assertEqual(len(reader.calls), 1)
                self.assertEqual(result["table"][0]["input"], "full input")
                self.assertEqual(
                    result["table"][0]["attrs_string"]["company_id"], "0012"
                )
                self.assertTrue(result["query_layer_coverage"]["content"])
                self.assertFalse(result["query_layer_coverage"]["full_public_request"])
                self.assertEqual(result["table"][0]["start_time"], WHEN)

    def test_trace_metadata_is_preserved_in_complete_raw_result(self):
        for metadata in ('{"revision":"new","flag":false}', "{}", None):
            with self.subTest(metadata=metadata):
                reader, result = self.run_page(
                    "traces", [{**self.row("traces"), "metadata": metadata}]
                )
                self.assertEqual(len(reader.calls), 1)
                self.assertIn("metadata", result["table"][0])
                self.assertEqual(result["table"][0]["metadata"], metadata)
                self.assertFalse(result["query_layer_coverage"]["full_public_request"])

    def test_missing_duplicate_foreign_or_changed_content_never_counts_as_complete(
        self,
    ):
        for entity in ("traces", "spans"):
            row = self.row(entity)
            version_key = "_root_version" if entity == "traces" else "_version"
            for content in (
                [],
                [row, row],
                [{**row, version_key: 4}],
                [{**row, "start_time": WHEN.replace(minute=31)}],
                [{**row, "project_id": "22222222-2222-4222-8222-222222222222"}],
            ):
                with (
                    self.subTest(entity=entity, content=content),
                    self.assertRaises((replay.ReplayError, ValueError)),
                ):
                    self.run_page(entity, content)

    def test_requested_trace_attributes_preserve_json_types_and_long_values(self):
        values = {
            "string_id": "0012",
            "numeric_id": 12,
            "flag": False,
            "long": "x" * 1001,
        }
        attributes = [
            {
                "project_id": PROJECT,
                "trace_id": "trace",
                "attribute_key": key,
                "attribute_value_json": json.dumps(value),
            }
            for key, value in values.items()
        ]
        reader, result = self.run_page(
            "traces", [self.row("traces")], attributes, list(values)
        )
        self.assertEqual(
            [sql for sql, _ in reader.calls], ["SELECT content", "SELECT attributes"]
        )
        self.assertEqual(
            result["table"][0]["replay_requested_attributes"],
            {key: [value] for key, value in values.items()},
        )
        self.assertEqual(
            result["hydration_phases"],
            [
                {"name": "content", "rows": 1},
                {"name": "requested_attributes", "rows": 4},
            ],
        )

    def test_unrequested_key_foreign_trace_and_duplicate_attribute_are_rejected(self):
        good = {
            "project_id": PROJECT,
            "trace_id": "trace",
            "attribute_key": "a",
            "attribute_value_json": "12",
        }
        for attributes in (
            [{**good, "attribute_key": "foreign"}],
            [{**good, "trace_id": "foreign"}],
            [good, good],
        ):
            with (
                self.subTest(attributes=attributes),
                self.assertRaises(replay.ReplayError),
            ):
                self.run_page("traces", [self.row("traces")], attributes, ["a", "b"])

    def test_empty_and_incomplete_pages_do_not_start_content_queries(self):
        for payload in (
            {"query_complete": True, "table": []},
            {"query_complete": False, "table": [self.row("spans")]},
        ):
            reader = Reader([])
            result = hydration.hydrate_page(
                reader, self.builder("spans"), payload, entity="spans", request={}
            )
            self.assertEqual(reader.calls, [])
            self.assertEqual(result["query_complete"], payload["query_complete"])

    def test_malformed_requested_keys_do_not_silently_skip_attribute_loading(self):
        for raw in ("{", '"key"', '[""]', "[12]"):
            with self.subTest(raw=raw), self.assertRaises(replay.ReplayError):
                hydration.requested_attribute_keys({"params": {"attribute_keys": raw}})

    def test_deduplicated_content_is_rebuilt_from_its_items_before_merge(self):
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryReadState,
        )

        for entity in ("traces", "spans"):
            with self.subTest(entity=entity):
                reader, result = self.run_page(
                    entity,
                    [self.compacted(entity)],
                    items=self.items(),
                    state=TrajectoryReadState.READY,
                )
                self.assertEqual(
                    reader.content_builds, [(True, TrajectoryReadState.READY)]
                )
                row = result["table"][0]
                self.assertEqual(row["input"], FULL)
                self.assertEqual(row["output"], "full output")
                # The promoted attribute comes back from the rebuilt side and
                # the sentinel is gone, as the public page shows it.
                self.assertEqual(
                    json.loads(row["attributes_extra"]),
                    {"k": "v", "input.value": FULL},
                )
                for key in ("_content_state", "payload_envelope", "item_scope_id"):
                    self.assertNotIn(key, row)
                self.assertEqual(
                    result["hydration_phases"],
                    [
                        {"name": "content", "rows": 1},
                        {"name": "trajectory_items", "rows": 1},
                    ],
                )
                sql, params = reader.calls[1]
                self.assertIn("trajectory_items", sql)
                self.assertEqual(params["traj_project_id"], PROJECT)
                self.assertEqual(params["traj_pairs"], ((SCOPE, checksum(ITEM)),) * 2)

    def test_store_not_ready_reads_no_pointers_and_no_items(self):
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryReadState,
        )

        for entity in ("traces", "spans"):
            with self.subTest(entity=entity):
                content = {**self.row(entity), "input": "full input"}
                reader, result = self.run_page(entity, [content])
                self.assertEqual(
                    reader.content_builds, [(True, TrajectoryReadState.NOT_READY)]
                )
                self.assertEqual(len(reader.calls), 1)
                self.assertEqual(result["table"][0]["input"], "full input")
                self.assertNotIn("_content_state", result["table"][0])

    def test_unreadable_deduplicated_content_refuses_the_page(self):
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryReadState,
        )

        cases = (
            # The item is gone: only the preview is left.
            (TrajectoryReadState.READY, []),
            # The stored item does not rebuild the checksummed side.
            (TrajectoryReadState.READY, self.items(ITEM.replace("full", "fake"))),
            # The kill switch reads no item at all.
            (TrajectoryReadState.KILLED, None),
        )
        for entity in ("traces", "spans"):
            for state, items in cases:
                with (
                    self.subTest(entity=entity, state=state, items=items),
                    self.assertRaisesRegex(
                        replay.ReplayError, "REPLAY_TRAJECTORY_CONTENT_UNAVAILABLE"
                    ),
                ):
                    self.run_page(
                        entity, [self.compacted(entity)], items=items, state=state
                    )

    def test_items_not_yet_visible_is_the_typed_unavailable_error(self):
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryHydrationUnavailable,
            TrajectoryReadState,
        )

        fresh = self.compacted("traces", created_at=datetime.now(timezone.utc))
        with self.assertRaises(TrajectoryHydrationUnavailable) as caught:
            self.run_page("traces", [fresh], items=[], state=TrajectoryReadState.READY)
        self.assertEqual(caught.exception.code, "items_not_yet_visible")

    def test_trajectory_items_read_passes_the_readonly_validator(self):
        import replay_observe_queries_readonly as queries
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryReadState,
        )

        reader, _ = self.run_page(
            "traces",
            [self.compacted("traces")],
            items=self.items(),
            state=TrajectoryReadState.READY,
        )
        sql, params = reader.calls[1]
        self.assertTrue(queries.validate_select(sql, params, [PROJECT]))

    def test_session_routes_include_every_hydration_phase_without_changing_selection(self):
        from tracer.services.clickhouse.v2.query_builders.session_list import SessionListQueryBuilderV2

        builder = SessionListQueryBuilderV2(project_id=PROJECT, filters=[])
        rows = [{"session_id": "22222222-2222-4222-8222-222222222222"}]
        payload = {"query_complete": True, "table": rows, "has_more": True}
        phases = [[{"total_tokens": 17, "first_message": "full", "long": "K" * 1001}]]
        reader = Reader(phases)
        with patch.object(reader, "execute_ch_query", wraps=reader.execute_ch_query) as execute:
            result = hydration.hydrate_session_queries(reader, builder, payload, remaining_ms=lambda: 1234)
            self.assertEqual([c.kwargs for c in execute.call_args_list], [{"timeout_ms": 1234}])
        self.assertIs(result["table"], rows)
        self.assertTrue(result["has_more"])
        self.assertEqual(list(result["query_phases"]), ["hydration"])
        self.assertEqual(list(result["query_phases"].values()), phases)
        self.assertTrue(result["serial_enrichment_not_http_or_pg_overlay"])
        for sql, params in reader.calls:
            self.assertIn("project_id", sql)
            self.assertIn(rows[0]["session_id"], str(params))

    def test_session_empty_incomplete_and_failed_hydration_are_not_false_page_passes(self):
        builder = SimpleNamespace()
        for payload in ({"query_complete": False, "table": [{"session_id": "a"}]},
                        {"query_complete": True, "table": []}):
            reader = Reader([])
            result = hydration.hydrate_session_queries(reader, builder, payload, remaining_ms=lambda: 1)
            self.assertEqual(reader.calls, [])
            self.assertEqual(result["query_complete"], payload["query_complete"])
        def method(ids):
            return "SELECT hydration", {"ids": ids}

        builder = SimpleNamespace(build_page_hydration_query=method)
        with self.assertRaises(StopIteration):
            hydration.hydrate_session_queries(Reader([]), builder,
                {"query_complete": True, "table": [{"session_id": "a"}]}, remaining_ms=lambda: 1)


    def test_session_entity_dispatch_hydrates_once_under_public_route_policy(self):
        import replay_observe_queries_readonly as queries
        from tracer.tests.test_session_positive_witness_page import builder, leaf
        # Every typed picker map takes the walk, so a number or boolean leaf
        # routes exactly like a string one. Those two kinds used to keep the
        # candidate lane, whose any-span witness dies before start at long
        # windows on a high-volume tenant (see ``prefers_bounded_filter_page``).
        # Same matrix as the public-route dispatch test in
        # ``tracer.tests.test_session_list_bounded_view``.
        for kind, preferred in (("text", True), ("mixed", True), ("number", True), ("boolean", True)):
            filters = [leaf("company", ["alpha"], "text", "in")]
            if kind in {"mixed", "number"}:
                filters.append(leaf("other", False, "boolean") if kind == "mixed" else leaf("other", 7))
            elif kind == "boolean":
                filters = [leaf("flag", True, "boolean")]
            rows = [{"session_id": "22222222-2222-4222-8222-222222222222"}]
            payload = {"query_complete": True, "table": rows, "has_more": False}
            reader = Reader(([] if preferred else [rows]) + [[{}]])
            reader.remaining_read_ms = lambda: 60000
            adapter = queries.CandidateQueries(SimpleNamespace(relational_metadata=None),
                {"scope": {"project_id": PROJECT}}, [PROJECT])
            with self.subTest(kind=kind), patch.object(queries, "collect_selector_page", return_value=payload) as bounded, \
                    patch.object(hydration, "hydrate_session_queries", wraps=hydration.hydrate_session_queries) as hydrate:
                result = adapter.entity_list(reader, {"surface": "sessions", "request": {"target_rows": 25}},
                                             builder(*filters).filters)
            self.assertEqual(bounded.call_count, int(preferred))
            self.assertEqual(hydrate.call_count, 1)
            self.assertEqual(len(reader.calls), 1 if preferred else 2)
            self.assertEqual(result["table"], rows)
            self.assertEqual(list(result["query_phases"]), ["hydration"])
            self.assertEqual(result["session_order_mode"], "uuid_string" if preferred else "uuid")

    def runner_row(self, entity, answer):
        """One trace or span case through the replay runner's own dispatch.

        Returns the ledger row, the reader, and in order every read-state
        probe statement, the state selection ran under and the state the
        content SQL was built under. The app's default probe never answers:
        a page read under it shows up in ``default_probes``.
        """
        import replay_observe_queries_readonly as queries
        from django.test import override_settings
        from tracer.services.clickhouse.v2 import trajectory_hydration as store
        from tracer.services.clickhouse.v2.query_builders.span_list import (
            SpanListQueryBuilderV2,
        )
        from tracer.services.clickhouse.v2.query_builders.trace_list import (
            TraceListQueryBuilderV2,
        )

        events, default_probes = [], []

        def probe(sql, params, names):
            events.append("probe")
            return answer()

        def default_probe(sql, params, names):
            default_probes.append(sql)
            raise ConnectionRefusedError("the configured endpoint is never read")

        def select(*args):
            events.append(("selection", store.trajectory_read_state()))
            return {"query_complete": True, "table": [self.row(entity)]}

        def build_content_query(*args, **kwargs):
            events.append(("content", store.trajectory_read_state()))
            return "SELECT content", {}

        reader = Reader([[{**self.row(entity), "input": "full input"}]])
        reader.close = lambda: None
        reader.deadline = float("inf")
        reader.remaining_read_ms = lambda: 60000
        reader.read_state_probe = lambda: store.ReadStateProbe("replay-test", probe)
        builder = (
            SpanListQueryBuilderV2 if entity == "spans" else TraceListQueryBuilderV2
        )
        adapter = queries.CandidateQueries(
            SimpleNamespace(
                relational_metadata=None, safety_seconds=60, verify_trace_ids=False
            ),
            {"scope": {"project_id": PROJECT}},
            [PROJECT],
        )
        store.reset_read_state_cache()
        self.addCleanup(store.reset_read_state_cache)
        with (
            # A true flag lets the app's own probe assume READY when it
            # cannot connect; the runner's probe must assume nothing.
            override_settings(
                FI_TRAJECTORY_STORE_READ_ENABLED=True,
                FI_TRAJECTORY_HYDRATION_KILL=False,
                FI_TRAJECTORY_READ_PROBE_CLUSTER="",
            ),
            patch.object(
                store,
                "_default_probe",
                return_value=store.ReadStateProbe("ch25", default_probe),
            ),
            patch.object(queries, "ReadOnlyExecutor", return_value=reader),
            patch.object(queries, "normalize_filters", return_value=[]),
            patch.object(queries, "collect_selector_page", side_effect=select),
            patch.object(
                builder, "build_content_query", side_effect=build_content_query
            ),
        ):
            row = adapter.run(
                {
                    "id": "case",
                    "surface": entity,
                    "period": "7D",
                    "target_ms": 5000,
                    "blocked": None,
                    "request": {"target_rows": 25},
                }
            )
        return row, reader, events, default_probes

    def test_runner_pages_read_under_the_state_probed_on_its_own_connection(self):
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryReadState,
        )

        for entity in ("traces", "spans"):
            with self.subTest(entity=entity):
                # No pointer column and no trajectory_items table: NOT_READY.
                row, reader, events, default_probes = self.runner_row(
                    entity, lambda: []
                )
                self.assertEqual(row["status"], "COMPLETE_UNVERIFIED")
                self.assertEqual(row["trajectory_read_state"], "not_ready")
                # The schema is read first, and selection and the content SQL
                # both use what the runner's own connection answered.
                self.assertTrue(events[:-2])
                self.assertEqual(set(events[:-2]), {"probe"})
                self.assertEqual(
                    events[-2:],
                    [
                        ("selection", TrajectoryReadState.NOT_READY),
                        ("content", TrajectoryReadState.NOT_READY),
                    ],
                )
                self.assertEqual(default_probes, [])
                self.assertEqual([sql for sql, _ in reader.calls], ["SELECT content"])
                phases = {p["name"]: p for p in row["local_timing_phases"]}
                self.assertTrue(phases["trajectory_read_state"]["completed"])

    def test_runner_probe_failure_refuses_the_page_and_assumes_no_state(self):
        def unanswered():
            raise ConnectionResetError("the probe statement got no answer")

        for entity in ("traces", "spans"):
            with self.subTest(entity=entity):
                row, reader, events, default_probes = self.runner_row(
                    entity, unanswered
                )
                # A true flag still assumes nothing: the page is refused with
                # the typed code before selection, and no content is read.
                self.assertEqual(row["status"], "ERROR")
                self.assertEqual(
                    row["exception_class"], "TrajectoryHydrationUnavailable"
                )
                self.assertEqual(row["error_code"], "read_state_probe_failed")
                self.assertEqual(events, ["probe"])
                self.assertEqual(reader.calls, [])
                self.assertEqual(default_probes, [])
                phases = {p["name"]: p for p in row["local_timing_phases"]}
                self.assertFalse(phases["trajectory_read_state"]["completed"])

    def test_runner_probe_reads_metadata_readonly_outside_the_query_ledger(self):
        import replay_observe_queries_readonly as queries
        from django.test import override_settings
        from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryReadState,
            probe_read_state,
        )

        args = SimpleNamespace(
            host="unused.invalid", port=1, database="test", safety_seconds=60
        )
        driver = Mock()
        driver.execute.return_value = []
        with patch("clickhouse_driver.Client", return_value=driver):
            reader = queries.ReadOnlyExecutor(args, [PROJECT], time.monotonic() + 60)
        self.addCleanup(reader.close)
        with override_settings(
            FI_TRAJECTORY_STORE_READ_ENABLED=None,
            FI_TRAJECTORY_HYDRATION_KILL=False,
            FI_TRAJECTORY_READ_PROBE_CLUSTER="",
        ):
            state = probe_read_state(reader.read_state_probe())
        self.assertIs(state, TrajectoryReadState.NOT_READY)
        self.assertEqual(reader.calls, [])
        self.assertTrue(driver.execute.call_args_list)
        for call in driver.execute.call_args_list:
            self.assertTrue(call.args[0].startswith("SELECT "))
            self.assertTrue(call.kwargs["query_id"].startswith(reader.prefix))
            self.assertEqual(call.kwargs["settings"]["readonly"], 2)
            self.assertEqual(call.kwargs["settings"]["max_threads"], 1)
            self.assertLessEqual(call.kwargs["settings"]["max_execution_time"], 3)
        # Anything but a plain metadata read is refused before the driver.
        probe = reader.read_state_probe()
        executed = driver.execute.call_count
        for sql, code in (
            ("SHOW TABLES", "SELECT_ONLY"),
            (
                "SELECT * FROM url('http://unused.invalid', CSV)",
                "EXTERNAL_TABLE_FUNCTION_FORBIDDEN",
            ),
            ("SELECT 1 SETTINGS readonly = 0", "INLINE_SAFETY_SETTING_OVERRIDE"),
        ):
            with (
                self.subTest(code=code),
                self.assertRaisesRegex(replay.ReplayError, code),
            ):
                probe.run(sql, {}, ())
        with (
            patch.object(reader, "remaining_read_ms", return_value=0),
            self.assertRaises(ReadDeadlineExceeded),
        ):
            probe.run("SELECT currentDatabase() AS database", {}, ("database",))
        self.assertEqual(driver.execute.call_count, executed)


if __name__ == "__main__":
    unittest.main()
