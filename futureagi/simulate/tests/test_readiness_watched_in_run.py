"""Readiness on tools the build certified as watched inside the agent.

An agent whose tools are framework-decorated functions (an OpenAI Agents SDK ``@function_tool``,
say) gets ``mode: unreachable`` entries that name the module and callable. The build's tool
certification marks those ``runtime_only`` when the source defines the callable, and the run
watches it. Readiness must not hold every scenario back on them; it still must on an
``unreachable`` entry the build did not certify.
"""

import pytest

from simulate.services.harness_readiness.findings import (
    structural_findings,
    watched_in_run,
)

pytestmark = pytest.mark.unit


def _entry(tool, mode="unreachable", **extra):
    return {"tool": tool, "mode": mode, "module": "agent", "callable": tool, **extra}


def _certification(*tools):
    return {
        "id": "00000000-0000-0000-0000-000000000009",
        "kind": "tool_certification",
        "title": "Tool certification",
        "data": {
            "schema_version": "futureagi.tool-certification.v1",
            "tools": [
                {
                    "tool": name,
                    "entrypoint_mode": mode,
                    "availability": availability,
                    "probe_mode": "runtime_only",
                }
                for name, mode, availability in tools
            ],
        },
    }


def _documents(entries, *outputs):
    return {"contract": {"tool_entrypoints": entries}, "stage_outputs": list(outputs)}


def _finding(documents):
    return structural_findings(documents["contract"], watched_in_run(documents))


def test_unreachable_tools_certified_as_watched_do_not_block():
    documents = _documents(
        [_entry("get_order"), _entry("issue_refund", effect="write")],
        _certification(
            ("get_order", "unreachable", "runtime_only"),
            ("issue_refund", "unreachable", "runtime_only"),
        ),
    )
    assert watched_in_run(documents) == {"get_order", "issue_refund"}
    assert _finding(documents) is None


def test_only_the_uncertified_unreachable_tool_still_blocks():
    documents = _documents(
        [_entry("get_order"), _entry("closure")],
        _certification(
            ("get_order", "unreachable", "runtime_only"),
            ("closure", "unreachable", "rejected"),
        ),
    )
    finding = _finding(documents)
    assert finding is not None
    assert finding.reason_code == "tool_unreachable"
    assert finding.reason == "No reachable implementation for: closure"


def test_unreachable_tools_without_a_certification_still_block():
    documents = _documents([_entry("get_order")])
    assert watched_in_run(documents) == frozenset()
    finding = _finding(documents)
    assert finding is not None
    assert finding.reason == "No reachable implementation for: get_order"


def test_a_watched_name_never_excuses_a_service_entry_with_no_service():
    documents = _documents(
        [_entry("refund", mode="service", endpoint="", service="")],
        _certification(("refund", "unreachable", "runtime_only")),
    )
    finding = _finding(documents)
    assert finding is not None
    assert finding.reason == "No reachable implementation for: refund"


def test_runtime_only_from_another_mode_is_not_read_as_watched():
    # A voice worker's own tools certify as entrypoint_mode "runtime", a provider's as "provider";
    # neither is the unreachable-but-watched case, so neither is read as one.
    documents = _documents(
        [_entry("lookup")],
        _certification(
            ("lookup", "runtime", "runtime_only"),
            ("lookup", "provider", "runtime_only"),
        ),
    )
    assert watched_in_run(documents) == frozenset()
    assert _finding(documents) is not None


@pytest.mark.parametrize(
    "documents",
    [
        None,
        {},
        {"stage_outputs": None},
        {
            "stage_outputs": [
                "not a mapping",
                {"kind": "tool_certification", "data": None},
            ]
        },
        {
            "stage_outputs": [
                {
                    "kind": "tool_certification",
                    "data": {"tools": [None, {"availability": "runtime_only"}]},
                }
            ]
        },
        {
            "stage_outputs": [
                {
                    "kind": "other",
                    "data": {
                        "tools": [
                            {
                                "tool": "x",
                                "availability": "runtime_only",
                                "entrypoint_mode": "unreachable",
                            }
                        ]
                    },
                }
            ]
        },
    ],
)
def test_malformed_or_absent_stage_outputs_watch_nothing(documents):
    assert watched_in_run(documents) == frozenset()


def test_the_readiness_report_reads_the_watched_tools_from_the_pairing():
    # Both readers of the contract's tool finding (the report's rows and the measured tool-routing reading) go
    # through `_structural`, so the watched tools must reach it from the pairing's own documents.
    from types import SimpleNamespace

    from simulate.services.harness_readiness import rules

    entries = [_entry("get_order"), _entry("issue_refund")]
    watched = _certification(
        ("get_order", "unreachable", "runtime_only"),
        ("issue_refund", "unreachable", "runtime_only"),
    )
    pairing = SimpleNamespace(
        environment_version=SimpleNamespace(documents=_documents(entries, watched))
    )
    unwatched = SimpleNamespace(
        environment_version=SimpleNamespace(documents=_documents(entries))
    )

    assert rules._structural(pairing) is None
    assert rules._structural(unwatched) is not None


@pytest.mark.parametrize("probe_mode", ["runtime_only", None])
def test_certification_evidence_fallback_passes_for_fresh_watched_tools(probe_mode):
    from types import SimpleNamespace

    from simulate.services.harness_readiness import rules
    from simulate.services.harness_readiness.evidence import Evidence

    entries = [_entry("get_order")]
    pairing = SimpleNamespace(
        environment_version=SimpleNamespace(documents=_documents(entries))
    )
    tool_row = {
        "tool": "get_order",
        "entrypoint_mode": "unreachable",
        "availability": "runtime_only",
    }
    if probe_mode is not None:
        tool_row["probe_mode"] = probe_mode
    evidence = Evidence(
        source="pair_certificate",
        checks={},
        tools=[tool_row],
        actions=[],
        checked_at=None,
    )

    assert rules._structural(pairing, evidence=evidence) is None


@pytest.mark.parametrize(
    ("entrypoint_mode", "availability", "probe_mode"),
    [
        ("unreachable", "rejected", "runtime_only"),
        ("unreachable", "rejected", None),
        ("orphan", "rejected", "runtime_only"),
        ("missing", "rejected", "runtime_only"),
        ("ambiguous", "rejected", "runtime_only"),
        ("provider", "runtime_only", "runtime_only"),
        ("runtime", "runtime_only", "runtime_only"),
        ("service", "runtime_only", "runtime_only"),
        ("import", "certified", "disposable_world"),
    ],
)
def test_certification_evidence_fallback_excludes_rejected_and_non_watched_modes(
    entrypoint_mode, availability, probe_mode
):
    from types import SimpleNamespace

    from simulate.services.harness_readiness import rules
    from simulate.services.harness_readiness.evidence import Evidence

    entries = [_entry("get_order")]
    pairing = SimpleNamespace(
        environment_version=SimpleNamespace(documents=_documents(entries))
    )
    tool_row = {
        "tool": "get_order",
        "entrypoint_mode": entrypoint_mode,
        "availability": availability,
    }
    if probe_mode is not None:
        tool_row["probe_mode"] = probe_mode
    evidence = Evidence(
        source="pair_certificate",
        checks={},
        tools=[tool_row],
        actions=[],
        checked_at=None,
    )

    finding = rules._structural(pairing, evidence=evidence)
    assert finding is not None
    assert finding.reason_code == "tool_unreachable"


def test_certification_evidence_fallback_excludes_stale_ancestor_certificate():
    from types import SimpleNamespace

    from simulate.services.harness_readiness import rules
    from simulate.services.harness_readiness.evidence import Evidence

    entries = [_entry("get_order")]
    pairing = SimpleNamespace(
        environment_version=SimpleNamespace(documents=_documents(entries))
    )
    evidence = Evidence(
        source="build_certificate",
        checks={},
        tools=[
            {
                "tool": "get_order",
                "entrypoint_mode": "unreachable",
                "availability": "runtime_only",
                "probe_mode": "runtime_only",
            }
        ],
        actions=[],
        checked_at=None,
        made_for=SimpleNamespace(id=123),
    )

    finding = rules._structural(pairing, evidence=evidence)
    assert finding is not None
    assert finding.reason_code == "tool_unreachable"


@pytest.mark.parametrize(
    ("source", "unreadable"),
    [
        ("pair_certificate", True),
        ("build_certificate", True),
        ("none", False),
    ],
)
def test_certification_evidence_fallback_fails_closed_when_unreadable_or_absent(
    source, unreadable
):
    from types import SimpleNamespace

    from simulate.services.harness_readiness import rules
    from simulate.services.harness_readiness.evidence import Evidence

    entries = [_entry("get_order")]
    pairing = SimpleNamespace(
        environment_version=SimpleNamespace(documents=_documents(entries))
    )
    evidence = Evidence(
        source=source,
        checks={},
        tools=[
            {
                "tool": "get_order",
                "entrypoint_mode": "unreachable",
                "availability": "runtime_only",
                "probe_mode": "runtime_only",
            }
        ],
        actions=[],
        checked_at=None,
        unreadable=unreadable,
    )

    finding = rules._structural(pairing, evidence=evidence)
    assert finding is not None
    assert finding.reason_code == "tool_unreachable"


def test_certification_evidence_fallback_does_not_override_recorded_tool_certification():
    from types import SimpleNamespace

    from simulate.services.harness_readiness import rules
    from simulate.services.harness_readiness.evidence import Evidence

    entries = [_entry("get_order")]
    recorded = _certification(("get_order", "unreachable", "rejected"))
    pairing = SimpleNamespace(
        environment_version=SimpleNamespace(documents=_documents(entries, recorded))
    )
    evidence = Evidence(
        source="pair_certificate",
        checks={},
        tools=[
            {
                "tool": "get_order",
                "entrypoint_mode": "unreachable",
                "availability": "runtime_only",
                "probe_mode": "runtime_only",
            }
        ],
        actions=[],
        checked_at=None,
    )

    finding = rules._structural(pairing, evidence=evidence)
    assert finding is not None
    assert finding.reason_code == "tool_unreachable"


def test_rows_uses_certification_evidence_fallback_for_watched_tools(monkeypatch):
    from types import SimpleNamespace

    from simulate.services.harness_readiness import rules
    from simulate.services.harness_readiness.evidence import Evidence

    monkeypatch.setattr(rules.release, "current_harness_version", lambda *_: None)

    entries = [_entry("get_order")]
    pairing = SimpleNamespace(
        agent_version=None,
        environment=SimpleNamespace(id=1, organization_id=1, kind="code"),
        environment_version=SimpleNamespace(
            id=1,
            documents=_documents(entries),
            agent_version_id=None,
        ),
        suite_version=SimpleNamespace(id=1, documents={}),
        runtime=None,
    )
    tool_row = {
        "tool": "get_order",
        "entrypoint_mode": "unreachable",
        "availability": "runtime_only",
        "probe_mode": "runtime_only",
    }
    evidence = Evidence(
        source="pair_certificate",
        checks={
            "static": "passed",
            "processes": "passed",
            "chat_ingress": "passed",
            "tool_contract": "1/1",
            "action_behavior": "1/1",
        },
        tools=[tool_row],
        actions=[],
        routed=[{"tool": "get_order", "routed": True}],
        checked_at=None,
    )

    by_id = {row["id"]: row for row in rules.rows(pairing, evidence, None, runs=[])}
    assert by_id["tool_routing"]["status"] == "supported"
    assert by_id["tool_routing"]["reason_code"] is None

    rejected_evidence = Evidence(
        source="pair_certificate",
        checks=evidence.checks,
        tools=[{**tool_row, "availability": "rejected"}],
        actions=[],
        routed=evidence.routed,
        checked_at=None,
    )
    rejected_by_id = {
        row["id"]: row for row in rules.rows(pairing, rejected_evidence, None, runs=[])
    }
    assert rejected_by_id["tool_routing"]["status"] == "blocked"
    assert rejected_by_id["tool_routing"]["reason_code"] == "tool_unreachable"
