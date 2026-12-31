"""Refreshing a Knowledge Base source whose file was uploaded again."""

import dataclasses
import io
from types import SimpleNamespace
from unittest import mock

import pytest
from django.core.cache import cache
from django.test import override_settings

from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import Files, KnowledgeBaseFile
from model_hub.services.kb_snapshot import KnowledgeBaseSnapshotError
from simulate.services import (
    harness_source_generation,
    harness_source_refresh,
    harness_sources,
)
from simulate.services import harness_source_reviews as reviews
from simulate.services.harness_versioning import diffs, drafts, versions
from simulate.services.hosted_harness import HostedHarnessError
from simulate.tests.test_harness_sources import (  # noqa: F401
    _sourced_environment,
    source_processor,
)
from simulate.tests.test_harness_versioning_backfill import (
    storage as _storage_fixture,  # noqa: F401
)

OLD_TEXT = "Refunds take five days.\n\nShipping is free.\n\nReturns need a receipt."
NEW_TEXT = (
    "Prices include tax.\n\nRefunds take five days.\n\nShipping costs five dollars."
)


@pytest.fixture(autouse=True)
def _world_snapshot_present(monkeypatch):
    monkeypatch.setattr(
        "simulate.services.harness_sources.world_snapshot_missing", lambda env: False
    )


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True


@pytest.fixture(autouse=True)
def staging_expiry_scheduled(monkeypatch):
    monkeypatch.setattr(harness_sources, "_schedule_staging_expiry", lambda key: None)


@pytest.fixture(autouse=True)
def _clear_verdicts():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def saves():
    """Save as the Save bar does for a fixture environment that is never resealed."""
    versions_path = "simulate.services.harness_versioning.versions"
    with (
        override_settings(
            HARNESS_BUNDLE_CERTIFY_ENABLED=True,
            HARNESS_REQUIRE_VALIDATE_BEFORE_SAVE=False,
        ),
        mock.patch(f"{versions_path}._default_runtime", return_value=object()),
        mock.patch(f"{versions_path}._cached_sealed", return_value=(None, "")),
    ):
        yield


# --- units, diff and merge (no database) -------------------------------------------


class TestDiff:
    CITING = {
        1: [{"scenario_key": "cites-a", "name": "a"}],
        2: [{"scenario_key": "cites-b", "name": "b"}],
        3: [{"scenario_key": "cites-c", "name": "c"}],
        4: [{"scenario_key": "cites-d", "name": "d"}],
    }

    def _pdf_diff(self):
        return harness_source_refresh.diff_units(
            ["A", "B", "C", "D"],
            ["N", "A", "B2", "D"],
            upstream_file_id="file-2",
            paged=True,
            citing=self.CITING,
        )

    def test_pdf_pages_are_added_changed_and_removed(self):
        diff = self._pdf_diff()
        assert [
            (item["kind"], item["location"], item["before"], item["after"])
            for item in diff.changes
        ] == [
            ("added", {"page": 1}, None, "N"),
            ("changed", {"page": 2}, "B", "B2"),
            ("removed", {"page": 3}, "C", None),
        ]

    def test_changed_page_lists_its_scenarios_and_moved_or_removed_pages_are_stale(
        self,
    ):
        diff = self._pdf_diff()
        changed = next(item for item in diff.changes if item["kind"] == "changed")
        assert [one["scenario_key"] for one in changed["scenarios"]] == ["cites-b"]
        # Page 1 (A moved to page 2) and page 3 (removed); page 4 stayed at 4.
        assert [(one["scenario_key"], one["location"]) for one in diff.stale] == [
            ("cites-a", {"page": 1}),
            ("cites-c", {"page": 3}),
        ]
        assert diff.stale[0]["before"] == "A"

    def test_ids_are_stable_and_tied_to_the_upstream_file(self):
        first, second = self._pdf_diff(), self._pdf_diff()
        assert [one["id"] for one in first.changes + first.stale] == [
            one["id"] for one in second.changes + second.stale
        ]
        other = harness_source_refresh.diff_units(
            ["A", "B", "C", "D"],
            ["N", "A", "B2", "D"],
            upstream_file_id="file-3",
            paged=True,
        )
        assert not {one["id"] for one in first.changes} & {
            one["id"] for one in other.changes
        }

    def test_repeated_content_gets_distinct_ids(self):
        diff = harness_source_refresh.diff_units(
            ["x", "", ""], ["x"], upstream_file_id="f", paged=True
        )
        ids = [one["id"] for one in diff.changes]
        assert len(ids) == 2 and len(set(ids)) == 2

    def test_text_paragraphs_list_no_scenarios(self):
        old = harness_source_refresh.text_units(OLD_TEXT)
        new = harness_source_refresh.text_units(NEW_TEXT)
        diff = harness_source_refresh.diff_units(
            old, new, upstream_file_id="f", paged=False
        )
        assert sorted(item["kind"] for item in diff.changes) == [
            "added",
            "changed",
            "removed",
        ]
        assert all(item["location"] is None for item in diff.changes)
        assert all(item["scenarios"] == [] for item in diff.changes)
        assert diff.stale == []

    def test_merge_keeps_unticked_paragraphs(self):
        old = harness_source_refresh.text_units(OLD_TEXT)
        new = harness_source_refresh.text_units(NEW_TEXT)
        diff = harness_source_refresh.diff_units(
            old, new, upstream_file_id="f", paged=False
        )
        changed = next(item["id"] for item in diff.changes if item["kind"] == "changed")
        everything = {item["id"] for item in diff.changes}
        assert harness_source_refresh.merged_units(old, new, diff, everything) == new
        assert harness_source_refresh.merged_units(
            old, new, diff, everything - {changed}
        ) == ["Prices include tax.", "Refunds take five days.", "Shipping is free."]

    def test_empty_pdf_page_is_an_empty_unit(self):
        from pypdf import PdfWriter

        writer = PdfWriter()
        writer.add_blank_page(width=72, height=72)
        out = io.BytesIO()
        writer.write(out)
        assert harness_source_refresh.pdf_units(out.getvalue()) == [""]

    def test_citations_are_read_per_page_from_the_rows_usage(self):
        row = {
            "used_by": [
                {
                    "scenario_key": "one",
                    "name": "one",
                    "citations": [
                        {"source_id": "src_a", "page": 2},
                        {"source_id": "src_b", "page": 1},
                    ],
                },
                # A scenario with no key is matched by name, as the suite diff does.
                {
                    "scenario_key": None,
                    "name": "two",
                    "citations": [{"source_id": "src_a", "page": 2, "row": None}],
                },
                {"scenario_key": "three", "name": "three", "citations": []},
            ]
        }
        assert harness_source_refresh._citing(row, "src_a") == {
            2: [
                {"scenario_key": "one", "name": "one"},
                {"scenario_key": "two", "name": "two"},
            ]
        }
        assert harness_source_refresh._citing({}, "src_a") == {}


# --- the environment flow ----------------------------------------------------------


def _http(user, workspace):
    return SimpleNamespace(
        user=user, organization=user.organization, workspace=workspace, headers={}
    )


PDF_OLD = ["Alpha page.", "Bravo page.", "Charlie page.", "Delta page."]
# November is inserted, Bravo changed and Charlie removed: Alpha moves to page 2.
PDF_NEW = ["November page.", "Alpha page.", "Bravo page revised.", "Delta page."]
# The generated scenario cites page 1 (Alpha), which moves, so it goes out of date.
STALE_KEY = "grounded-1"


def _pdf(pages: list[str]) -> bytes:
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    font = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
    )
    for text in pages:
        page = writer.add_blank_page(width=612, height=792)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
        )
        content = DecodedStreamObject()
        content.set_data(f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode())
        page[NameObject("/Contents")] = writer._add_object(content)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def _kb_file(storage, kb, name, content):
    file = Files.no_workspace_objects.create(
        name=name,
        uploaded_url="http://invalid.invalid/ignored",
        status=StatusType.COMPLETED.value,
    )
    kb.files.add(file)
    data = content.encode() if isinstance(content, str) else content
    extension = name.rsplit(".", 1)[-1]
    storage.objects[f"knowledge-base/{kb.id}/{file.id}.{extension}"] = data
    return file


def _accepted_source(
    storage,
    processor,
    environment,
    user,
    workspace,
    auth_client,
    name="guide.txt",
    content=OLD_TEXT,
):
    """Import a Knowledge Base file, generate its scenarios and save the pair."""
    processor.template = versions.suite_documents(
        drafts.edit_sides(environment)["suite"]
    )[0]
    kb = KnowledgeBaseFile.no_workspace_objects.create(
        name="Support",
        organization=user.organization,
        workspace=workspace,
        status=StatusType.COMPLETED.value,
    )
    file = _kb_file(storage, kb, name, content)
    environment.refresh_from_db()
    http = _http(user, workspace)
    basis = drafts.draft_refs(environment)["environment"]
    expected = {"id": basis.id, "revision": basis.revision}
    version = str(environment.environment_version_id)
    prepared = harness_sources.prepare_source_import(
        http,
        environment,
        {"kb_id": str(kb.id), "file_ids": [str(file.id)]},
        expected_environment_version_id=version,
        expected_draft=expected,
    )
    source_id = processor.pins[-1]["source_id"]
    harness_sources.accept_source_import(
        http,
        environment,
        import_ref=prepared["import_ref"],
        expected_environment_version_id=version,
        expected_draft=expected,
        expected_draft_digest=prepared["draft_digest"],
        review={
            "expected_draft_digest": prepared["draft_digest"],
            "record_reviews": [],
            "policy_reviews": [],
            "reference_reviews": [
                {
                    "source_id": source_id,
                    "audience": {"tested_agent": True, "participant_ids": []},
                }
            ],
        },
    )
    generation = reviews.HarnessSourceScenarioGeneration.objects.get(
        review_id=prepared["import_ref"]
    )
    assert harness_source_generation.process(generation.id)["state"] == "completed"
    drafts_path = f"/simulate/api/harness-environments/{environment.id}/drafts/"
    refreshed = auth_client.get(drafts_path).json()
    saved = auth_client.post(
        drafts_path + "save/",
        {
            "drafts": [
                {
                    "piece": piece,
                    "expected_parent_id": refreshed[piece]["parent_id"],
                    "expected_revision": refreshed[piece]["revision"],
                }
                for piece in ("environment", "suite")
            ],
            "idempotency_key": "save-import",
        },
        format="json",
    )
    assert saved.status_code == 200, saved.json()
    environment.refresh_from_db()
    return kb, file, source_id


def _reupload(storage, kb, file, content):
    """Delete the file as Knowledge Base removal does, and upload the same name again."""
    Files.all_objects.filter(pk=file.pk).update(deleted=True)
    return _kb_file(storage, kb, file.name, content)


def _row(auth_client, environment, source_id):
    body = auth_client.get(
        f"/simulate/api/harness-environments/{environment.id}/sources/"
    ).json()
    return next(one for one in body["sources"] if one["source_id"] == source_id)


def _changes_path(environment, source_id):
    return f"/simulate/api/harness-environments/{environment.id}/sources/{source_id}/changes/"


@pytest.fixture
def refreshed(user, workspace, request, auth_client):
    storage = request.getfixturevalue("_storage_fixture")
    processor = request.getfixturevalue("source_processor")
    environment = _sourced_environment(user, workspace, "source-refresh")
    kb, file, source_id = _accepted_source(
        storage, processor, environment, user, workspace, auth_client
    )
    upstream = _reupload(storage, kb, file, NEW_TEXT)
    return SimpleNamespace(
        storage=storage,
        environment=environment,
        kb=kb,
        file=file,
        upstream=upstream,
        source_id=source_id,
        processor=processor,
    )


@pytest.fixture
def refreshed_pdf(user, workspace, request, auth_client):
    storage = request.getfixturevalue("_storage_fixture")
    processor = request.getfixturevalue("source_processor")
    environment = _sourced_environment(user, workspace, "source-refresh-pdf")
    kb, file, source_id = _accepted_source(
        storage,
        processor,
        environment,
        user,
        workspace,
        auth_client,
        name="guide.pdf",
        content=_pdf(PDF_OLD),
    )
    upstream = _reupload(storage, kb, file, _pdf(PDF_NEW))
    return SimpleNamespace(
        storage=storage,
        environment=environment,
        kb=kb,
        file=file,
        upstream=upstream,
        source_id=source_id,
        processor=processor,
    )


def _suite_docs(environment) -> dict:
    environment.refresh_from_db()
    return {
        diffs.scenario_key(doc): doc
        for doc in versions.suite_documents(drafts.edit_sides(environment)["suite"])
    }


def _apply_all(auth_client, path, body):
    return auth_client.post(
        path + "accept/",
        {
            "accepted": [one["id"] for one in body["changes"] + body["stale"]],
            **body["basis"],
        },
        format="json",
    )


@pytest.mark.django_db
class TestPdfRefresh:
    def test_pdf_changes_and_out_of_date_scenarios_are_listed(
        self, refreshed_pdf, auth_client
    ):
        environment = refreshed_pdf.environment
        row = _row(auth_client, environment, refreshed_pdf.source_id)
        assert [one["scenario_key"] for one in row["used_by"]] == [STALE_KEY]
        body = auth_client.get(_changes_path(environment, refreshed_pdf.source_id))
        body = body.json()
        assert [(one["kind"], one["location"]) for one in body["changes"]] == [
            ("added", {"page": 1}),
            ("changed", {"page": 2}),
            ("removed", {"page": 3}),
        ]
        assert [(one["scenario_key"], one["location"]) for one in body["stale"]] == [
            (STALE_KEY, {"page": 1})
        ]
        assert body["partial_allowed"] is False
        assert body["next_versions"]["suite"] is not None

    def test_apply_everything_removes_the_ticked_out_of_date_scenarios(
        self, refreshed_pdf, auth_client, user, saves
    ):
        environment = refreshed_pdf.environment
        path = _changes_path(environment, refreshed_pdf.source_id)
        body = auth_client.get(path).json()
        before = _suite_docs(environment)
        assert STALE_KEY in before

        response = _apply_all(auth_client, path, body)

        assert response.status_code == 202, response.json()
        row = reviews.HarnessSourceReview.objects.get(pk=response.json()["review_id"])
        assert row.state == "accepted"
        assert row.basis["refresh"]["stale_keys"] == [STALE_KEY]
        assert row.basis["refresh"]["reviewer_id"] == str(user.id)
        refresh = row.receipt["refresh"]
        assert refresh["saved"] is True, refresh
        environment.refresh_from_db()
        assert refresh["suite_version"] == {
            "id": str(environment.suite_version_id),
            "version_number": environment.suite_version.version_number,
        }
        assert refresh["environment_version"] == {
            "id": str(environment.environment_version_id),
            "version_number": environment.environment_version.version_number,
        }
        # The drawer's versions line named the numbers the apply made.
        assert body["next_versions"] == {
            "environment": environment.environment_version.version_number,
            "suite": environment.suite_version.version_number,
        }
        after = _suite_docs(environment)
        assert STALE_KEY not in after
        # Kept scenarios go through unchanged.
        assert after == {key: doc for key, doc in before.items() if key != STALE_KEY}
        summary_row = _row(auth_client, environment, refreshed_pdf.source_id)
        assert summary_row["origin"]["file_id"] == str(refreshed_pdf.upstream.id)
        assert summary_row["changed_upstream"] is None
        # The Sources table usage matches the citations left in the suite.
        assert summary_row["used_by"] == []
        assert reviews.public_review(row)["refresh"] == refresh

    def test_a_partial_tick_on_a_pdf_is_refused(self, refreshed_pdf, auth_client):
        path = _changes_path(refreshed_pdf.environment, refreshed_pdf.source_id)
        body = auth_client.get(path).json()
        response = auth_client.post(
            path + "accept/",
            {
                "accepted": [one["id"] for one in body["changes"][1:]],
                **body["basis"],
            },
            format="json",
        )
        assert response.status_code == 422
        assert response.json()["error"] == "source_partial_unsupported"
        assert not reviews.HarnessSourceReview.objects.filter(
            basis__has_key="refresh"
        ).exists()

    def test_validate_before_save_leaves_both_drafts_open(
        self, refreshed_pdf, auth_client, monkeypatch, saves
    ):
        monkeypatch.setattr(drafts, "validation_available", lambda environment: True)
        environment = refreshed_pdf.environment
        path = _changes_path(environment, refreshed_pdf.source_id)
        version = environment.environment_version_id
        with override_settings(HARNESS_REQUIRE_VALIDATE_BEFORE_SAVE=True):
            body = auth_client.get(path).json()
            assert body["saves_as_versions"] is False
            response = _apply_all(auth_client, path, body)
        assert response.status_code == 202, response.json()
        row = reviews.HarnessSourceReview.objects.get(pk=response.json()["review_id"])
        assert row.state == "accepted"
        assert row.receipt["refresh"]["saved"] is False
        assert row.receipt["refresh"]["error"] == "validation_required"
        environment.refresh_from_db()
        assert environment.environment_version_id == version
        assert drafts.fresh_draft(environment, "environment") is not None
        assert drafts.fresh_draft(environment, "suite") is not None


@pytest.mark.django_db
class TestRefresh:
    def test_reupload_is_flagged_on_the_source_row(self, refreshed, auth_client):
        row = _row(auth_client, refreshed.environment, refreshed.source_id)
        assert row["changed_upstream"]["upstream_file_id"] == str(refreshed.upstream.id)
        assert row["changed_upstream"]["review_hold"] is None

    def test_identical_bytes_are_flagged_until_the_changes_are_read(
        self, user, workspace, request, auth_client
    ):
        storage = request.getfixturevalue("_storage_fixture")
        processor = request.getfixturevalue("source_processor")
        environment = _sourced_environment(user, workspace, "source-refresh-same")
        kb, file, source_id = _accepted_source(
            storage, processor, environment, user, workspace, auth_client
        )
        _reupload(storage, kb, file, OLD_TEXT)
        assert _row(auth_client, environment, source_id)["changed_upstream"]
        body = auth_client.get(_changes_path(environment, source_id)).json()
        assert body["changes"] == [] and body["stale"] == []
        with mock.patch.object(harness_sources, "_get_private") as read:
            assert _row(auth_client, environment, source_id)["changed_upstream"] is None
        read.assert_not_called()

    def test_another_workspace_sees_no_change(self, refreshed, user):
        import uuid

        rows = [
            {
                "source_id": refreshed.source_id,
                "origin": {
                    "kind": "knowledge_base",
                    "kb_id": str(refreshed.kb.id),
                    "file_id": str(refreshed.file.id),
                },
            }
        ]
        scope = {"organization_id": user.organization_id, "workspace_id": uuid.uuid4()}
        assert (
            harness_source_refresh.upstream_changes(
                refreshed.environment,
                rows,
                {"organization_id": user.organization_id, "workspace_id": None},
            )
            == {}
        )
        assert (
            harness_source_refresh.upstream_changes(refreshed.environment, rows, scope)
            == {}
        )

    def test_another_org_gets_404_on_both_endpoints(self, refreshed, auth_client, user):
        from accounts.models.organization import Organization
        from accounts.models.workspace import Workspace
        from accounts.tests.test_rbac_regressions import _admin_client

        path = _changes_path(refreshed.environment, refreshed.source_id)
        body = auth_client.get(path).json()
        other_org = Organization.objects.create(name="Other org")
        other_workspace = Workspace.objects.filter(
            organization=other_org, is_default=True
        ).first() or Workspace.objects.create(
            name="Other",
            organization=other_org,
            created_by=user,
            is_default=True,
            is_active=True,
        )
        outsider = _admin_client(other_org, other_workspace)
        assert outsider.get(path).status_code == 404
        response = outsider.post(
            path + "accept/",
            {"accepted": [one["id"] for one in body["changes"]], **body["basis"]},
            format="json",
        )
        assert response.status_code == 404
        assert not reviews.HarnessSourceReview.objects.filter(
            basis__has_key="refresh"
        ).exists()

    def test_detection_adds_two_files_queries_for_any_number_of_sources(
        self, refreshed, user, workspace
    ):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        second_kb = KnowledgeBaseFile.no_workspace_objects.create(
            name="Billing",
            organization=user.organization,
            workspace=workspace,
            status=StatusType.COMPLETED.value,
        )
        second = _kb_file(refreshed.storage, second_kb, "billing.txt", OLD_TEXT)
        _reupload(refreshed.storage, second_kb, second, NEW_TEXT)

        def kb_row(source_id, kb, file):
            return {
                "source_id": source_id,
                "origin": {
                    "kind": "knowledge_base",
                    "kb_id": str(kb.id),
                    "file_id": str(file.id),
                },
            }

        one = [kb_row(refreshed.source_id, refreshed.kb, refreshed.file)]
        two = [*one, kb_row("src_second", second_kb, second)]
        scope = {"organization_id": user.organization_id, "workspace_id": workspace.id}
        files_table = f'"{Files._meta.db_table}"'
        totals = []
        for rows in (one, two):
            with CaptureQueriesContext(connection) as queries:
                changed = harness_source_refresh.upstream_changes(
                    refreshed.environment, rows, scope
                )
            assert set(changed) == {row["source_id"] for row in rows}
            files_queries = [
                one for one in queries.captured_queries if files_table in one["sql"]
            ]
            assert len(files_queries) == 2
            totals.append(len(queries.captured_queries))
        # No query per source.
        assert totals[0] == totals[1]

    def test_reading_the_changes_reads_each_copy_once(self, refreshed, auth_client):
        from model_hub.services import kb_snapshot

        path = _changes_path(refreshed.environment, refreshed.source_id)
        with (
            mock.patch.object(
                harness_sources, "_get_private", wraps=harness_sources._get_private
            ) as pinned_reads,
            mock.patch.object(
                kb_snapshot,
                "get_private_object",
                wraps=kb_snapshot.get_private_object,
            ) as upstream_reads,
        ):
            response = auth_client.get(path)
        assert response.status_code == 200, response.json()
        assert pinned_reads.call_count == 1
        assert upstream_reads.call_count == 1

    def test_refresh_decisions_carry_accepted_rules_and_accept_new_ticked_text(
        self, refreshed, auth_client, monkeypatch
    ):
        summary_row = _row(auth_client, refreshed.environment, refreshed.source_id)
        previous = reviews.HarnessSourceReview.objects.get(pk=summary_row["review_id"])
        real_pinned_copy = harness_source_refresh.pinned_copy

        def accepted_policy(review, source_id):
            pinned = real_pinned_copy(review, source_id)
            return dataclasses.replace(
                pinned,
                source={
                    **pinned.source,
                    "accepted_rule_ids": ["accepted-before"],
                    "visibility": "evaluator_only",
                },
            )

        monkeypatch.setattr(harness_source_refresh, "pinned_copy", accepted_policy)
        row = SimpleNamespace(
            basis={
                "refresh": {
                    "from_review_id": str(previous.id),
                    "source_id": refreshed.source_id,
                }
            },
            organization_id=previous.organization_id,
            workspace_id=previous.workspace_id,
        )
        old, new = "Refunds take five days.", "Prices include tax."
        staged = {
            "draft_payload": {
                "draft_digest": "sha256:refresh",
                "sources": [
                    {
                        "pin": {"source_id": refreshed.source_id, "role": "policy"},
                        "statements": [
                            {"statement_id": "old", "text": old},
                            {"statement_id": "new", "text": new},
                        ],
                    },
                    {"pin": {"source_id": "src_other", "role": "reference"}},
                ],
                "proposals": {
                    "policy_rules": [
                        {
                            "rule_id": "accepted-before",
                            "statement_id": "old",
                            "status": "supported",
                        },
                        {
                            "rule_id": "kept-reference",
                            "statement_id": "old",
                            "status": "supported",
                        },
                        {
                            "rule_id": "new-text",
                            "statement_id": "new",
                            "status": "supported",
                        },
                        {
                            "rule_id": "new-unsupported",
                            "statement_id": "new",
                            "status": "unsupported",
                        },
                    ]
                },
            }
        }

        decisions = harness_source_refresh.refresh_decisions(row, staged)

        assert decisions["expected_draft_digest"] == "sha256:refresh"
        (policy,) = decisions["policy_reviews"]
        assert policy["audience"] == {"tested_agent": False, "participant_ids": []}
        assert {rule["rule_id"]: rule["decision"] for rule in policy["rules"]} == {
            "accepted-before": "accepted",
            "kept-reference": "reference_only",
            "new-text": "accepted",
            "new-unsupported": "reference_only",
        }
        assert [one["source_id"] for one in decisions["reference_reviews"]] == [
            "src_other"
        ]

    def test_a_scenario_edit_after_the_request_cancels_the_refresh(
        self, refreshed, auth_client, user, monkeypatch
    ):
        environment = refreshed.environment
        accept_refresh = reviews._accept_refresh

        def edit_then_accept(review_id):
            environment.refresh_from_db()
            first, *rest = versions.suite_documents(
                drafts.edit_sides(environment)["suite"]
            )
            drafts.write_suite_edit(
                environment, [{**first, "instruction": "Ask again."}, *rest], user=user
            )
            accept_refresh(review_id)

        monkeypatch.setattr(reviews, "_accept_refresh", edit_then_accept)
        path = _changes_path(environment, refreshed.source_id)
        body = auth_client.get(path).json()
        response = _apply_all(auth_client, path, body)
        assert response.status_code == 202, response.json()
        row = reviews.HarnessSourceReview.objects.get(pk=response.json()["review_id"])
        assert row.state == "cancelled"
        assert reviews.public_review(row)["acceptance_error"] == (
            harness_source_generation.UNSAVED_SCENARIO_EDITS
        )
        assert drafts.fresh_draft(environment, "environment") is None

    def test_a_blocking_diagnostic_cancels_the_refresh(
        self, refreshed, auth_client, monkeypatch
    ):
        processor = refreshed.processor
        prepare = processor.prepare

        def blocked(payload):
            result = prepare(payload)
            result["result"]["draft"]["diagnostics"] = [
                {"code": "source_text_unreadable", "severity": "blocking", "span": {}}
            ]
            return result

        monkeypatch.setattr(processor, "prepare", blocked)
        environment = refreshed.environment
        path = _changes_path(environment, refreshed.source_id)
        body = auth_client.get(path).json()
        response = _apply_all(auth_client, path, body)
        assert response.status_code == 202, response.json()
        row = reviews.HarnessSourceReview.objects.get(pk=response.json()["review_id"])
        assert row.state == "cancelled"
        assert reviews.public_review(row)["acceptance_error"] == (
            "source_text_unreadable"
        )
        assert drafts.fresh_draft(environment, "environment") is None

    def test_an_open_suite_draft_holds_the_review(self, refreshed, auth_client, user):
        environment = refreshed.environment
        first, *rest = versions.suite_documents(drafts.edit_sides(environment)["suite"])
        drafts.write_suite_edit(
            environment, [{**first, "instruction": "Ask again."}, *rest], user=user
        )
        row = _row(auth_client, environment, refreshed.source_id)
        assert row["changed_upstream"]["review_hold"] == "draft_open"
        body = auth_client.get(_changes_path(environment, refreshed.source_id)).json()
        response = auth_client.post(
            _changes_path(environment, refreshed.source_id) + "accept/",
            {
                "accepted": [one["id"] for one in body["changes"]],
                **body["basis"],
            },
            format="json",
        )
        assert response.status_code == 409
        assert response.json()["error"] == "draft_open"

    def test_text_changes_are_listed_without_scenarios(self, refreshed, auth_client):
        environment = refreshed.environment
        body = auth_client.get(_changes_path(environment, refreshed.source_id)).json()
        assert sorted(one["kind"] for one in body["changes"]) == [
            "added",
            "changed",
            "removed",
        ]
        assert all(one["scenarios"] == [] for one in body["changes"])
        assert body["stale"] == []
        assert body["partial_allowed"] is True
        assert body["basis"] == {
            "expected_environment_version_id": str(environment.environment_version_id),
            "upstream_file_id": str(refreshed.upstream.id),
        }
        again = auth_client.get(_changes_path(environment, refreshed.source_id)).json()
        assert [one["id"] for one in again["changes"]] == [
            one["id"] for one in body["changes"]
        ]

    def test_apply_everything_saves_a_new_environment_version(
        self, refreshed, auth_client, user, saves
    ):
        environment = refreshed.environment
        path = _changes_path(environment, refreshed.source_id)
        body = auth_client.get(path).json()
        response = auth_client.post(
            path + "accept/",
            {"accepted": [one["id"] for one in body["changes"]], **body["basis"]},
            format="json",
        )
        assert response.status_code == 202, response.json()
        review_id = response.json()["review_id"]
        row = reviews.HarnessSourceReview.objects.get(pk=review_id)
        assert row.state == "accepted"
        # A refresh queues no scenario generation.
        assert not reviews.HarnessSourceScenarioGeneration.objects.filter(
            review=row
        ).exists()
        assert row.basis["refresh"]["reviewer_id"] == str(user.id)
        refresh = row.receipt["refresh"]
        assert refresh["saved"] is True, refresh
        environment.refresh_from_db()
        assert refresh["environment_version"] == {
            "id": str(environment.environment_version_id),
            "version_number": environment.environment_version.version_number,
        }
        # The drawer's versions line named the number the apply made.
        assert body["next_versions"]["environment"] == (
            environment.environment_version.version_number
        )
        assert body["next_versions"]["suite"] is None
        summary_row = _row(auth_client, environment, refreshed.source_id)
        assert summary_row["filename"] == "guide.txt"
        assert summary_row["origin"]["file_id"] == str(refreshed.upstream.id)
        assert summary_row["changed_upstream"] is None
        # The marker stays server-side; the review read names the versions.
        public = reviews.public_review(row)
        assert "refresh" not in public["scope"]
        assert public["refresh"] == refresh
        assert public["scenario_generation"] is None

    def test_partial_apply_keeps_the_unticked_paragraph(
        self, refreshed, auth_client, saves
    ):
        environment = refreshed.environment
        path = _changes_path(environment, refreshed.source_id)
        body = auth_client.get(path).json()
        kept = next(one for one in body["changes"] if one["kind"] == "changed")
        response = auth_client.post(
            path + "accept/",
            {
                "accepted": [
                    one["id"] for one in body["changes"] if one["id"] != kept["id"]
                ],
                **body["basis"],
            },
            format="json",
        )
        assert response.status_code == 202, response.json()
        row = reviews.HarnessSourceReview.objects.get(pk=response.json()["review_id"])
        assert row.state == "accepted"
        pinned = harness_source_refresh.pinned_copy(row, refreshed.source_id)
        assert pinned.origin["parsed_original"] is True
        assert pinned.text() == (
            "Prices include tax.\n\nRefunds take five days.\n\nShipping is free."
        )
        again = auth_client.get(path).json()
        assert again["changes"] == [] and again["stale"] == []

    @pytest.mark.parametrize(
        "change, status",
        [
            ({"expected_environment_version_id": None}, 409),
            ({"upstream_file_id": None}, 409),
            ({"accepted": ["0" * 24]}, 422),
            ({"accepted": []}, 422),
        ],
    )
    def test_refusals(self, refreshed, auth_client, change, status):
        import uuid

        environment = refreshed.environment
        path = _changes_path(environment, refreshed.source_id)
        body = auth_client.get(path).json()
        payload = {"accepted": [one["id"] for one in body["changes"]], **body["basis"]}
        for key, value in change.items():
            payload[key] = value if value is not None else str(uuid.uuid4())
        response = auth_client.post(path + "accept/", payload, format="json")
        assert response.status_code == status, response.json()
        assert not reviews.HarnessSourceReview.objects.filter(
            basis__has_key="refresh"
        ).exists()

    def test_a_viewer_cannot_apply(self, refreshed, auth_client, user, workspace):
        from accounts.tests.test_rbac_regressions import _viewer_client

        path = _changes_path(refreshed.environment, refreshed.source_id)
        body = auth_client.get(path).json()
        viewer = _viewer_client(user.organization, workspace)
        response = viewer.post(
            path + "accept/",
            {"accepted": [one["id"] for one in body["changes"]], **body["basis"]},
            format="json",
        )
        assert response.status_code == 403

    def test_upstream_read_errors_keep_their_code(
        self, refreshed, auth_client, monkeypatch
    ):
        def refuse(*args, **kwargs):
            raise KnowledgeBaseSnapshotError(
                "source_limit_exceeded", "Too large.", status_code=413
            )

        monkeypatch.setattr(harness_sources, "capture_knowledge_base_selection", refuse)
        response = auth_client.get(
            _changes_path(refreshed.environment, refreshed.source_id)
        )
        assert response.status_code == 413
        assert response.json()["error"] == "source_limit_exceeded"

    def test_import_accept_refuses_a_refresh_row(
        self, refreshed, auth_client, user, workspace, monkeypatch
    ):
        # Stop after staging, so the row is still to be accepted.
        monkeypatch.setattr(reviews, "_accept_refresh", lambda review_id: None)
        environment = refreshed.environment
        path = _changes_path(environment, refreshed.source_id)
        body = auth_client.get(path).json()
        response = auth_client.post(
            path + "accept/",
            {"accepted": [one["id"] for one in body["changes"]], **body["basis"]},
            format="json",
        )
        row = reviews.HarnessSourceReview.objects.get(pk=response.json()["review_id"])
        assert row.state == "ready"
        with pytest.raises(HostedHarnessError) as refused:
            reviews.accept_environment_review(
                _http(user, workspace),
                environment,
                row.id,
                version_id=row.basis["environment_version_id"],
                draft=row.basis["draft"],
                draft_digest=row.draft_digest,
                decisions={},
            )
        assert refused.value.status_code == 409

    def test_a_failed_apply_cancels_the_refresh_and_writes_no_draft(
        self, refreshed, auth_client, monkeypatch
    ):
        def fail(*args, **kwargs):
            raise HostedHarnessError("source_snapshot_invalid", "no", status_code=409)

        monkeypatch.setattr(harness_sources, "apply_environment_review", fail)
        environment = refreshed.environment
        path = _changes_path(environment, refreshed.source_id)
        body = auth_client.get(path).json()
        response = auth_client.post(
            path + "accept/",
            {"accepted": [one["id"] for one in body["changes"]], **body["basis"]},
            format="json",
        )
        row = reviews.HarnessSourceReview.objects.get(pk=response.json()["review_id"])
        assert row.state == "cancelled"
        assert reviews.public_review(row)["acceptance_error"] == (
            "source_snapshot_invalid"
        )
        assert drafts.fresh_draft(environment, "environment") is None

    def test_a_refused_save_leaves_the_drafts_open_once(
        self, refreshed, auth_client, monkeypatch
    ):
        def refuse(*args, **kwargs):
            raise HostedHarnessError("validation_required", "no", status_code=409)

        monkeypatch.setattr(drafts, "save_drafts", refuse)
        environment = refreshed.environment
        path = _changes_path(environment, refreshed.source_id)
        body = auth_client.get(path).json()
        version = environment.environment_version_id
        response = auth_client.post(
            path + "accept/",
            {"accepted": [one["id"] for one in body["changes"]], **body["basis"]},
            format="json",
        )
        row = reviews.HarnessSourceReview.objects.get(pk=response.json()["review_id"])
        assert row.state == "accepted"
        assert row.receipt["refresh"] == {
            "saved": False,
            "error": "validation_required",
            "environment_version": None,
            "suite_version": None,
        }
        assert drafts.fresh_draft(environment, "environment") is not None
        environment.refresh_from_db()
        assert environment.environment_version_id == version
        receipt = dict(row.receipt)
        harness_source_refresh.finish_source_refresh(row.id)
        row.refresh_from_db()
        assert row.receipt == receipt
