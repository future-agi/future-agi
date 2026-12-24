"""A gateway or knowledge-base change keeps what its marker says it was."""

from datetime import timedelta

import pytest
from django.utils import timezone

from tracer.models.why import ChangeMarker
from tracer.services.why import events, marked_detail


@pytest.mark.parametrize(
    ("sent", "kept"),
    [
        ("46%", 0.46),
        ("46", 0.46),
        (" 0.46 ", 0.46),
        ("1", 1.0),
        ("100%", 1.0),
        ("0", 0.0),
        ("150", None),
        ("-5", None),
        ("nan", None),
        ("inf", None),
        ("about half", None),
        ("", None),
        (46, None),
        (None, None),
    ],
)
def test_a_share_is_read_from_text_as_a_fraction(sent, kept):
    assert marked_detail.share(sent) == kept


def test_a_gateway_marker_names_its_rule_and_routed_share():
    metadata = {"rule": "Runs over 8k tokens → larger model", "routed_share": "46%"}
    assert marked_detail.detail("gateway", metadata) == {
        "rule": "Runs over 8k tokens → larger model",
        "routed_share": 0.46,
    }
    # A rule alone is still the change's detail; a share it cannot read is
    # left out.
    assert marked_detail.detail("gateway", {"rule": "  Cache  greetings "}) == {
        "rule": "Cache greetings",
        "routed_share": None,
    }
    long = marked_detail.detail("gateway", {"rule": "x" * 400})
    assert len(long["rule"]) == marked_detail.MAX_TEXT


def test_a_kb_marker_names_its_document_and_how_often_it_was_found():
    metadata = {"doc": "refund-policy.md", "found_before": "62%", "found_after": "18"}
    assert marked_detail.detail("kb", metadata) == {
        "doc": "refund-policy.md",
        "found_before": 0.62,
        "found_after": 0.18,
    }


@pytest.mark.parametrize(
    ("kind", "metadata"),
    [
        ("gateway", {}),
        ("gateway", {"url": "https://example.org"}),
        ("kb", {"summary": "Refreshed the docs"}),
        ("gateway", "not an object"),
        ("prompt", {"rule": "Runs over 8k tokens → larger model"}),
        ("model", {"doc": "refund-policy.md"}),
    ],
)
def test_other_markers_have_no_detail(kind, metadata):
    assert marked_detail.detail(kind, metadata) is None


@pytest.mark.django_db
def test_marked_changes_carry_the_gateway_and_kb_detail(observe_project):
    at = timezone.now() - timedelta(hours=2)

    def mark(kind, name, metadata):
        return ChangeMarker.no_workspace_objects.create(
            project=observe_project,
            organization_id=observe_project.organization_id,
            workspace_id=observe_project.workspace_id,
            kind=kind,
            name=name,
            at=at,
            source="api",
            metadata=metadata,
        )

    gateway = mark(
        "gateway",
        "Long-run routing",
        {"rule": "Runs over 8k tokens → larger model", "routed_share": "0.46"},
    )
    kb = mark("kb", "Refund policy refresh", {"doc": "refund-policy.md"})
    prompt = mark("prompt", "New prompt", {"rule": "not a prompt's"})
    marked = {
        event["id"].split(":")[1]: event
        for event in events.marked_changes(
            observe_project, at - timedelta(hours=1), at + timedelta(hours=1)
        )
    }
    assert marked[f"marked-{gateway.id}"]["diff"] == {
        "rule": "Runs over 8k tokens → larger model",
        "routed_share": 0.46,
    }
    assert marked[f"marked-{kb.id}"]["diff"] == {
        "doc": "refund-policy.md",
        "found_before": None,
        "found_after": None,
    }
    # Every other lane's marked change stays without a diff.
    assert marked[f"marked-{prompt.id}"]["diff"] is None
    assert marked[f"marked-{prompt.id}"]["ramp"] is None
