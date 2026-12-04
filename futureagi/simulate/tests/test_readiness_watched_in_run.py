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
        [_entry("refund", mode="service", endpoint="refunds", service="")],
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
