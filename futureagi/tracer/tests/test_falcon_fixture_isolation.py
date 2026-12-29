"""Unit tests for synthetic ClickHouse rollup and Redis fixture teardown isolation."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from tracer.tests._ch_seed import (
    _SPAN_ROLLUP_TABLES,
    delete_ch_span_rollups_for_project,
    delete_ch_spans,
    delete_ch_spans_for_project,
)
from tracer.tests._falcon_analysis import clear_owned_falcon_redis_state


def _fake_ch_client(existing_tables):
    client = MagicMock()
    client.query.return_value = SimpleNamespace(
        result_rows=[(name,) for name in existing_tables]
    )
    return client


class TestClickHouseSpanRollupTeardown:
    def test_deletes_only_existing_rollup_tables_for_target_project(self):
        client = _fake_ch_client(["dashboard_attr_rollup", "trace_count_rollup"])

        delete_ch_span_rollups_for_project("proj-owned", client=client)

        assert [call.args[0] for call in client.command.call_args_list] == [
            "ALTER TABLE dashboard_attr_rollup DELETE WHERE project_id = %(p)s "
            "SETTINGS mutations_sync = 2",
            "ALTER TABLE trace_count_rollup DELETE WHERE project_id = %(p)s "
            "SETTINGS mutations_sync = 2",
        ]
        for call in client.command.call_args_list:
            assert call.kwargs["parameters"] == {"p": "proj-owned"}
        client.close.assert_not_called()

    def test_delete_ch_spans_clears_rollups_only_when_project_ids_passed(self):
        client = _fake_ch_client(_SPAN_ROLLUP_TABLES)

        with patch("tracer.tests._ch_seed._get_ch_client", return_value=client):
            delete_ch_spans(["span-1"])

        assert len(client.command.call_args_list) == 1
        command = client.command.call_args_list[0].args[0]
        assert "ALTER TABLE spans DELETE WHERE id IN %(ids)s" in command
        client.query.assert_not_called()
        client.close.assert_called_once()

    def test_delete_ch_spans_with_project_ids_clears_base_and_rollups(self):
        client = _fake_ch_client(_SPAN_ROLLUP_TABLES)

        with patch("tracer.tests._ch_seed._get_ch_client", return_value=client):
            delete_ch_spans(["span-1"], project_ids=["proj-1", "proj-1"])

        commands = [call.args[0] for call in client.command.call_args_list]
        assert len(commands) == 4
        assert "ALTER TABLE spans DELETE WHERE id IN %(ids)s" in commands[0]
        for table in _SPAN_ROLLUP_TABLES:
            assert any(f"ALTER TABLE {table} DELETE" in cmd for cmd in commands[1:])
        client.close.assert_called_once()

    def test_delete_ch_spans_for_project_clears_spans_and_all_rollups(self):
        client = _fake_ch_client(_SPAN_ROLLUP_TABLES)

        with patch("tracer.tests._ch_seed._get_ch_client", return_value=client):
            delete_ch_spans_for_project("proj-2")

        commands = [call.args[0] for call in client.command.call_args_list]
        assert len(commands) == 4
        assert "ALTER TABLE spans DELETE WHERE project_id = %(p)s" in commands[0]
        for table in _SPAN_ROLLUP_TABLES:
            assert any(f"ALTER TABLE {table} DELETE" in cmd for cmd in commands[1:])
        client.close.assert_called_once()


class TestOwnedFalconRedisTeardown:
    def test_clears_only_owned_org_and_trace_keys(self):
        fake_store = {
            "ent:org-owned:falcon_ai": "1",
            "ent:org-other:falcon_ai": "1",
            "deep_analysis:running:proj-owned:trace-owned": "1",
            "deep_analysis:failed:proj-owned:trace-owned": "1",
            "deep_analysis:running:proj-other:trace-owned": "1",
            "deep_analysis:running:proj-owned:trace-other": "1",
        }

        class _FakeRedis:
            def scan_iter(self, match="*"):
                prefix = match.rstrip("*")
                return [k for k in list(fake_store) if k.startswith(prefix)]

            def delete(self, key):
                fake_store.pop(key, None)

        fake_redis = _FakeRedis()

        with (
            patch(
                "ee.usage.services.entitlements.get_request_redis",
                return_value=fake_redis,
            ),
            patch(
                "tracer.queries.deep_analysis_state.clear",
                side_effect=lambda tid, *, project_id: (
                    fake_store.pop(f"deep_analysis:running:{project_id}:{tid}", None),
                    fake_store.pop(f"deep_analysis:failed:{project_id}:{tid}", None),
                ),
            ),
        ):
            clear_owned_falcon_redis_state(
                org_ids=["org-owned"],
                project_trace_pairs=[("proj-owned", "trace-owned")],
            )

        assert "ent:org-owned:falcon_ai" not in fake_store
        assert "deep_analysis:running:proj-owned:trace-owned" not in fake_store
        assert "deep_analysis:failed:proj-owned:trace-owned" not in fake_store
        assert fake_store["ent:org-other:falcon_ai"] == "1"
        assert fake_store["deep_analysis:running:proj-other:trace-owned"] == "1"
        assert fake_store["deep_analysis:running:proj-owned:trace-other"] == "1"
