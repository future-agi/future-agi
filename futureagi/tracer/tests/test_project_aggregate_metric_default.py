"""The optional aggregate metric has a valid, explicit default."""

from django.test import SimpleTestCase

from tracer.serializers.project import ProjectUsersAggregateGraphDataRequestSerializer


class ProjectAggregateMetricDefaultTests(SimpleTestCase):
    def test_omitted_metric_selects_active_users(self):
        serializer = ProjectUsersAggregateGraphDataRequestSerializer(
            data={"project_id": "00000000-0000-0000-0000-000000000001"}
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(
            serializer.validated_data["req_data_config"],
            {"id": "active_users", "type": "SYSTEM_METRIC"},
        )

    def test_explicit_empty_metric_is_still_invalid(self):
        serializer = ProjectUsersAggregateGraphDataRequestSerializer(
            data={
                "project_id": "00000000-0000-0000-0000-000000000001",
                "req_data_config": {},
            }
        )
        self.assertFalse(serializer.is_valid())
        self.assertEqual(set(serializer.errors), {"req_data_config"})
