"""Regression coverage for organization-scoped mirrored prompt hydration."""

from types import SimpleNamespace

from tracer.services.trajectdb.filter_value_reads import _prompt_names, _prompt_versions


ORG = "org-a"
OTHER_ORG = "org-b"
VERSION = "version-a"
FOREIGN_VERSION = "version-b"
TEMPLATE = "template-a"
FOREIGN_TEMPLATE = "template-b"


class Analytics:
    def __init__(self):
        self.calls = []

    def execute(self, query, params, **kwargs):
        self.calls.append((query, params))
        if "promptversion" in query:
            rows = [
                (VERSION, TEMPLATE, "v1"),
                (FOREIGN_VERSION, FOREIGN_TEMPLATE, "secret-v9"),
            ]
            owner = params.get("organization_id")
            return SimpleNamespace(
                rows=[row for row in rows if owner is None or row[0] == VERSION]
            )
        if "prompttemplate" in query:
            rows = [(TEMPLATE, "Customer prompt"), (FOREIGN_TEMPLATE, "Secret prompt")]
            owner = params.get("organization_id")
            return SimpleNamespace(
                rows=[row for row in rows if owner is None or row[0] == TEMPLATE]
            )
        raise AssertionError(f"unexpected query: {query}")


def test_prompt_hydration_cannot_disclose_foreign_org_name_or_version():
    analytics = Analytics()
    organization = SimpleNamespace(id=ORG)

    assert _prompt_names(analytics, [VERSION, FOREIGN_VERSION], organization) == {
        VERSION: "Customer prompt"
    }
    assert _prompt_versions(analytics, [VERSION, FOREIGN_VERSION], organization) == {
        VERSION: "Customer prompt v1"
    }

    mirrored_queries = [query for query, _ in analytics.calls]
    assert mirrored_queries
    assert any("prompttemplate" in query and "organization_id" in query for query in mirrored_queries)
    assert any("promptversion" in query and "organization_id" not in query for query in mirrored_queries)
    assert all(
        params.get("organization_id") == ORG
        for query, params in analytics.calls
        if "prompt" in query
    )
