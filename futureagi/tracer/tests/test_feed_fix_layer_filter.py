"""A fix_layer copied from a listed issue finds that issue again."""

from uuid import uuid4

import pytest

from tracer.models.project import Project
from tracer.models.trace_error_analysis import TraceErrorGroup
from tracer.queries import feed

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("stored", ["Tools", "tools"])
def test_fix_layer_filter_takes_the_value_a_row_returns(
    organization, workspace, stored
):
    project = Project.objects.create(
        name=f"fix-layer-{uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    for cluster_id, layer in (("S-ONE", stored), ("S-TWO", "Prompt")):
        TraceErrorGroup.objects.create(
            project=project,
            cluster_id=cluster_id,
            error_type="scanner",
            issue_group="Tool Failures",
            fix_layer=layer,
        )

    def listed(**filters):
        page = feed.list_clusters([str(project.id)], **filters)
        return {row.cluster_id: row.fix_layer for row in page.data}

    returned = listed()["S-ONE"]

    assert returned == "tools"
    assert listed(fix_layer=returned) == {"S-ONE": "tools"}
    assert listed(fix_layer="Tools") == {"S-ONE": "tools"}
    assert listed(fix_layer="tool") == {}
