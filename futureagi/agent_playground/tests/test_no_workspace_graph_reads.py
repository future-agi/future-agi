import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from agent_playground.models.choices import GraphExecutionStatus, GraphVersionStatus
from agent_playground.models.graph import Graph
from agent_playground.models.graph_dataset import GraphDataset
from agent_playground.models.graph_execution import GraphExecution
from agent_playground.models.graph_version import GraphVersion
from agent_playground.utils.graph import get_graph_and_version
from agent_playground.views.dataset_link import GraphDatasetViewSet
from agent_playground.views.graph import GraphViewSet
from agent_playground.views.graph_execution import GraphExecutionViewSet
from model_hub.models.develop_dataset import Dataset
from tfc.tests.no_workspace_layout import dispatch_get, request_for

pytest_plugins = ["tfc.tests.no_workspace_layout"]
pytestmark = pytest.mark.django_db


def _seed_graph_rows(layout):
    graph_w1 = Graph.no_workspace_objects.create(
        name="Graph W1",
        organization=layout.org_a,
        workspace=layout.w1,
        created_by=layout.admin_a,
        is_template=False,
    )
    ver_w1 = GraphVersion.no_workspace_objects.create(
        graph=graph_w1, version_number=1, status=GraphVersionStatus.ACTIVE, tags=[]
    )
    ref_w1 = Graph.no_workspace_objects.create(
        name="Ref Graph W1",
        organization=layout.org_a,
        workspace=layout.w1,
        created_by=layout.admin_a,
        is_template=False,
    )
    GraphVersion.no_workspace_objects.create(
        graph=ref_w1, version_number=1, status=GraphVersionStatus.ACTIVE, tags=[]
    )

    graph_w2 = Graph.no_workspace_objects.create(
        name="Graph W2",
        organization=layout.org_a,
        workspace=layout.w2,
        created_by=layout.admin_a,
        is_template=False,
    )
    ver_w2 = GraphVersion.no_workspace_objects.create(
        graph=graph_w2, version_number=1, status=GraphVersionStatus.ACTIVE, tags=[]
    )

    graph_b = Graph.no_workspace_objects.create(
        name="Graph Org B",
        organization=layout.org_b,
        workspace=layout.w3,
        created_by=layout.admin_b_member_a,
        is_template=False,
    )
    ver_b = GraphVersion.no_workspace_objects.create(
        graph=graph_b, version_number=1, status=GraphVersionStatus.ACTIVE, tags=[]
    )

    sys_template = Graph.no_workspace_objects.create(
        name="System Template Graph",
        organization=None,
        workspace=None,
        created_by=None,
        is_template=True,
    )
    sys_ver = GraphVersion.no_workspace_objects.create(
        graph=sys_template, version_number=1, status=GraphVersionStatus.ACTIVE, tags=[]
    )

    ds_w1 = Dataset.no_workspace_objects.create(
        name="Graph DS W1",
        organization=layout.org_a,
        workspace=layout.w1,
        user=layout.admin_a,
        source="graph",
        model_type="GenerativeLLM",
    )
    gd_w1 = GraphDataset.no_workspace_objects.create(graph=graph_w1, dataset=ds_w1)

    ds_w2 = Dataset.no_workspace_objects.create(
        name="Graph DS W2",
        organization=layout.org_a,
        workspace=layout.w2,
        user=layout.admin_a,
        source="graph",
        model_type="GenerativeLLM",
    )
    gd_w2 = GraphDataset.no_workspace_objects.create(graph=graph_w2, dataset=ds_w2)

    ds_b = Dataset.no_workspace_objects.create(
        name="Graph DS Org B",
        organization=layout.org_b,
        workspace=layout.w3,
        user=layout.admin_b_member_a,
        source="graph",
        model_type="GenerativeLLM",
    )
    gd_b = GraphDataset.no_workspace_objects.create(graph=graph_b, dataset=ds_b)

    exec_w1 = GraphExecution.no_workspace_objects.create(
        graph_version=ver_w1,
        status=GraphExecutionStatus.PENDING,
        input_payload={"k": "v"},
    )
    exec_w2 = GraphExecution.no_workspace_objects.create(
        graph_version=ver_w2,
        status=GraphExecutionStatus.PENDING,
        input_payload={"k": "v"},
    )
    exec_b = GraphExecution.no_workspace_objects.create(
        graph_version=ver_b,
        status=GraphExecutionStatus.PENDING,
        input_payload={"k": "v"},
    )

    return {
        "graph_w1": graph_w1,
        "ver_w1": ver_w1,
        "ref_w1": ref_w1,
        "graph_w2": graph_w2,
        "ver_w2": ver_w2,
        "graph_b": graph_b,
        "ver_b": ver_b,
        "sys_template": sys_template,
        "sys_ver": sys_ver,
        "gd_w1": gd_w1,
        "gd_w2": gd_w2,
        "gd_b": gd_b,
        "exec_w1": exec_w1,
        "exec_w2": exec_w2,
        "exec_b": exec_b,
    }


def _drf_get_request(user, organization, workspace, query=None):
    factory = APIRequestFactory()
    raw = factory.get("/agent-playground/graphs/", data=query or {})
    force_authenticate(raw, user=user)
    # A viewset built outside as_view() has no action map until one is given.
    view = GraphViewSet(action_map={"get": "list"})
    req = view.initialize_request(raw)
    req.organization = organization
    req.workspace = workspace
    return req


def test_graph_viewset_queryset_and_templates_without_workspace(no_workspace_layout):
    rows = _seed_graph_rows(no_workspace_layout)

    member_view = GraphViewSet()
    member_view.action = "list"
    member_view.request = _drf_get_request(
        no_workspace_layout.member_a, no_workspace_layout.org_a, None
    )
    assert list(member_view.get_queryset()) == []

    cross_org_view = GraphViewSet()
    cross_org_view.action = "list"
    cross_org_view.request = _drf_get_request(
        no_workspace_layout.admin_b_member_a, no_workspace_layout.org_a, None
    )
    assert list(cross_org_view.get_queryset()) == []

    no_org_view = GraphViewSet()
    no_org_view.action = "list"
    no_org_view.request = _drf_get_request(no_workspace_layout.admin_a, None, None)
    assert list(no_org_view.get_queryset()) == []

    admin_view = GraphViewSet()
    admin_view.action = "list"
    admin_view.request = _drf_get_request(
        no_workspace_layout.admin_a, no_workspace_layout.org_a, None
    )
    admin_ids = set(admin_view.get_queryset().values_list("id", flat=True))
    assert admin_ids == {rows["graph_w1"].id, rows["ref_w1"].id, rows["graph_w2"].id}
    assert rows["graph_b"].id not in admin_ids

    w2_view = GraphViewSet()
    w2_view.action = "list"
    w2_view.request = _drf_get_request(
        no_workspace_layout.w2_member,
        no_workspace_layout.org_a,
        no_workspace_layout.w2,
    )
    assert set(w2_view.get_queryset().values_list("id", flat=True)) == {
        rows["graph_w2"].id
    }

    template_view = GraphViewSet()
    template_view.action = "list"
    template_view.request = _drf_get_request(
        no_workspace_layout.member_a,
        no_workspace_layout.org_a,
        None,
        query={"is_template": "true"},
    )
    assert rows["sys_template"].id in set(
        template_view.get_queryset().values_list("id", flat=True)
    )

    picker_view = GraphViewSet()
    picker_view.action = "retrieve_version"
    picker_view.request = _drf_get_request(
        no_workspace_layout.member_a, no_workspace_layout.org_a, None
    )
    picker_ids = set(picker_view.get_queryset().values_list("id", flat=True))
    assert rows["sys_template"].id in picker_ids
    assert rows["graph_w1"].id not in picker_ids


def test_referenceable_graphs_scoped_when_no_workspace(no_workspace_layout):
    rows = _seed_graph_rows(no_workspace_layout)
    view = GraphViewSet.as_view({"get": "referenceable_graphs"})

    member_resp = dispatch_get(
        view,
        f"/agent-playground/graphs/{rows['graph_w1'].id}/referenceable-graphs/",
        user=no_workspace_layout.member_a,
        organization=no_workspace_layout.org_a,
        workspace=None,
        pk=rows["graph_w1"].id,
    )
    assert member_resp.status_code == 404

    admin_resp = dispatch_get(
        view,
        f"/agent-playground/graphs/{rows['graph_w1'].id}/referenceable-graphs/",
        user=no_workspace_layout.admin_a,
        organization=no_workspace_layout.org_a,
        workspace=None,
        pk=rows["graph_w1"].id,
    )
    assert admin_resp.status_code == 200
    ref_ids = {str(item["id"]) for item in admin_resp.data["result"]["graphs"]}
    assert str(rows["ref_w1"].id) in ref_ids
    assert str(rows["graph_w2"].id) not in ref_ids


def test_graph_dataset_and_execution_querysets_scoped_without_workspace(
    no_workspace_layout,
):
    rows = _seed_graph_rows(no_workspace_layout)

    ds_member = GraphDatasetViewSet()
    ds_member.request = request_for(
        no_workspace_layout.member_a, no_workspace_layout.org_a, None
    )
    assert list(ds_member.get_queryset()) == []

    ds_admin = GraphDatasetViewSet()
    ds_admin.request = request_for(
        no_workspace_layout.admin_a, no_workspace_layout.org_a, None
    )
    assert set(ds_admin.get_queryset().values_list("id", flat=True)) == {
        rows["gd_w1"].id,
        rows["gd_w2"].id,
    }

    ds_w2 = GraphDatasetViewSet()
    ds_w2.request = request_for(
        no_workspace_layout.w2_member,
        no_workspace_layout.org_a,
        no_workspace_layout.w2,
    )
    assert set(ds_w2.get_queryset().values_list("id", flat=True)) == {rows["gd_w2"].id}

    ex_member = GraphExecutionViewSet()
    ex_member.request = request_for(
        no_workspace_layout.member_a, no_workspace_layout.org_a, None
    )
    assert list(ex_member.get_queryset()) == []

    ex_admin = GraphExecutionViewSet()
    ex_admin.request = request_for(
        no_workspace_layout.admin_a, no_workspace_layout.org_a, None
    )
    assert set(ex_admin.get_queryset().values_list("id", flat=True)) == {
        rows["exec_w1"].id,
        rows["exec_w2"].id,
    }

    ex_w2 = GraphExecutionViewSet()
    ex_w2.request = request_for(
        no_workspace_layout.w2_member,
        no_workspace_layout.org_a,
        no_workspace_layout.w2,
    )
    assert set(ex_w2.get_queryset().values_list("id", flat=True)) == {
        rows["exec_w2"].id
    }


def test_get_graph_and_version_scoped_without_workspace(no_workspace_layout):
    rows = _seed_graph_rows(no_workspace_layout)

    with pytest.raises(Graph.DoesNotExist):
        get_graph_and_version(
            request_for(no_workspace_layout.member_a, no_workspace_layout.org_a, None),
            rows["graph_w1"].id,
            rows["ver_w1"].id,
        )

    with pytest.raises(Graph.DoesNotExist):
        get_graph_and_version(
            request_for(
                no_workspace_layout.admin_b_member_a, no_workspace_layout.org_a, None
            ),
            rows["graph_w1"].id,
            rows["ver_w1"].id,
        )

    with pytest.raises(Graph.DoesNotExist):
        get_graph_and_version(
            request_for(no_workspace_layout.admin_a, None, None),
            rows["graph_w1"].id,
            rows["ver_w1"].id,
        )

    graph, version = get_graph_and_version(
        request_for(no_workspace_layout.admin_a, no_workspace_layout.org_a, None),
        rows["graph_w1"].id,
        rows["ver_w1"].id,
    )
    assert graph.id == rows["graph_w1"].id
    assert version.id == rows["ver_w1"].id

    graph_w2, version_w2 = get_graph_and_version(
        request_for(
            no_workspace_layout.w2_member,
            no_workspace_layout.org_a,
            no_workspace_layout.w2,
        ),
        rows["graph_w2"].id,
        rows["ver_w2"].id,
    )
    assert graph_w2.id == rows["graph_w2"].id
    assert version_w2.id == rows["ver_w2"].id
