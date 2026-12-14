"""Operator-tunable Skills bounds: read from settings, enforced where they apply."""

import io
import os
import subprocess
import sys
import uuid
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.conf import settings
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from model_hub.models.skills_hub_r3 import HubSkillDraftCheckpoint
from model_hub.services.skills_hub import checks, drafts, limits, packages
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.v12.authoring import (
    get_compiled_draft,
    preview_dependencies,
    save_context_draft,
)
from model_hub.services.skills_hub.v12.releases import review_context_release
from model_hub.services.skills_hub.v12.testing import (
    HARNESS_VERSION,
    prepare_context_test_plan,
)
from model_hub.tests.skills_hub import test_i2_integration as auth
from model_hub.tests.skills_hub.r3_l03 import conftest as context_fixtures

admin = auth.admin
principal = context_fixtures.principal
context_factory = context_fixtures.context_factory
publish_context = context_fixtures.publish_context

BACKEND = Path(__file__).resolve().parents[3]
KIB = 1024
MIB = 1024 * 1024
DESCRIPTION = "Use when a support request needs a clear and verifiable next step."
SKILL = f"---\nname: help-desk\ndescription: {DESCRIPTION}\n---\nFollow the policy.\n"


def stored(name, files):
    """A stored skill as the download view passes it to build_zip."""
    return {
        "name": name,
        "files": [{"path": "SKILL.md", "content": SKILL}, *files],
        "version": 1,
        "version_id": f"{name}-1",
        "digest": "sha256:" + "0" * 64,
        "label": None,
    }


def test_unset_settings_derive_todays_bounds():
    assert limits.derive(SimpleNamespace()) == {
        "MAX_TAGS": 20,
        "MAX_FILES": 200,
        "MAX_FILE_BYTES": 512 * KIB,
        "MAX_VERSION_BYTES": 2 * MIB,
        "MAX_ZIP_BYTES": 10 * MIB,
        "MAX_UNZIPPED_BYTES": 20 * MIB,
        "MAX_MULTIPART_BYTES": 21 * MIB,
        "MAX_IMPORT_SKILLS": 50,
        "MAX_LOOSE_FILES": 200,
        "STORED_MAX_FILES": 200,
        "STORED_MAX_FILE_BYTES": 512 * KIB,
        "STORED_MAX_VERSION_BYTES": 2 * MIB,
    }


def test_derived_bounds_follow_the_configured_ones():
    derived = limits.derive(
        SimpleNamespace(
            SKILLS_MAX_FILES=500,
            SKILLS_MAX_FILE_BYTES=MIB,
            SKILLS_MAX_VERSION_BYTES=4 * MIB,
            SKILLS_MAX_ZIP_BYTES=20 * MIB,
            SKILLS_MAX_IMPORT_SKILLS=100,
            SKILLS_MAX_TAGS=40,
        )
    )
    assert derived["MAX_FILE_BYTES"] == MIB
    assert derived["MAX_VERSION_BYTES"] == 4 * MIB
    assert derived["MAX_TAGS"] == 40
    assert derived["MAX_UNZIPPED_BYTES"] == 2 * derived["MAX_ZIP_BYTES"] == 40 * MIB
    assert derived["MAX_MULTIPART_BYTES"] == derived["MAX_UNZIPPED_BYTES"] + MIB
    assert derived["MAX_LOOSE_FILES"] == derived["MAX_FILES"] == 500
    assert derived["MAX_IMPORT_SKILLS"] == 100
    assert derived["STORED_MAX_FILES"] == 500
    assert derived["STORED_MAX_FILE_BYTES"] == MIB
    assert derived["STORED_MAX_VERSION_BYTES"] == 4 * MIB


def test_lowered_bounds_keep_the_defaults_for_stored_skills():
    derived = limits.derive(
        SimpleNamespace(
            SKILLS_MAX_FILES=3,
            SKILLS_MAX_FILE_BYTES=KIB,
            SKILLS_MAX_VERSION_BYTES=64 * KIB,
        )
    )
    assert derived["MAX_FILES"] == 3
    assert derived["MAX_FILE_BYTES"] == KIB
    assert derived["MAX_VERSION_BYTES"] == 64 * KIB
    assert derived["STORED_MAX_FILES"] == 200
    assert derived["STORED_MAX_FILE_BYTES"] == 512 * KIB
    assert derived["STORED_MAX_VERSION_BYTES"] == 2 * MIB


def test_module_bounds_are_the_loaded_settings():
    assert limits.MAX_FILES == settings.SKILLS_MAX_FILES
    for name, value in limits.derive(settings).items():
        assert getattr(limits, name) == value


def test_a_download_is_fixed_at_50_skills_and_100_mib():
    assert limits.MAX_DOWNLOAD_SKILLS == 50
    assert limits.MAX_DOWNLOAD_BYTES == 100 * MIB


def test_configured_settings_reach_the_enforced_bounds():
    # A fresh interpreter, since limits reads the settings once at import.
    loaded = subprocess.run(
        [
            sys.executable,
            "-c",
            "import django; django.setup(); "
            "from model_hub.services.skills_hub import checks, limits; "
            "files = [{'path': f'{i}.txt', 'content': 'x'} for i in range(4)]; "
            "message = next(item['message'] for item in "
            "checks.run_checks(files)['items'] if item['code'] == 'too_many_files'); "
            "print(limits.MAX_FILES, limits.MAX_LOOSE_FILES, "
            "limits.MAX_UNZIPPED_BYTES, limits.MAX_MULTIPART_BYTES, message)",
        ],
        env={**os.environ, "SKILLS_MAX_FILES": "3", "SKILLS_MAX_ZIP_BYTES": "2097152"},
        cwd=BACKEND,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert loaded.returncode == 0, loaded.stderr
    assert loaded.stdout.splitlines()[-1] == (
        "3 3 4194304 5242880 Keep each skill to 3 files or fewer."
    )


def test_a_lowered_bound_still_downloads_skills_stored_under_the_defaults(
    monkeypatch,
):
    lowered = limits.derive(
        SimpleNamespace(
            SKILLS_MAX_FILES=3,
            SKILLS_MAX_FILE_BYTES=KIB,
            SKILLS_MAX_VERSION_BYTES=64 * KIB,
        )
    )
    for name, value in lowered.items():
        monkeypatch.setattr(limits, name, value)
    files = [{"path": f"{index}.txt", "content": "x" * 512 * KIB} for index in range(3)]
    archive = packages.build_zip([stored("help-desk", files)], origin="local")
    with zipfile.ZipFile(io.BytesIO(archive)) as opened:
        assert {"help-desk/SKILL.md", "help-desk/2.txt"} <= set(opened.namelist())


def test_a_download_stays_within_its_byte_budget(monkeypatch):
    monkeypatch.setattr(limits, "MAX_DOWNLOAD_BYTES", MIB)
    files = [{"path": "large.txt", "content": "x" * 512 * KIB}]
    skills = [stored(f"skill-{index}", files) for index in range(2)]
    with pytest.raises(
        SkillsHubError, match=r"^Keep each download within 1 MiB\.$"
    ) as raised:
        packages.build_zip(skills, origin="local")
    assert raised.value.status == 413


@pytest.mark.parametrize(
    "size, text",
    [
        (512 * KIB, "512 KiB"),
        (2 * MIB, "2 MiB"),
        (10 * MIB, "10 MiB"),
        (20 * MIB, "20 MiB"),
        (1536 * KIB, "1,536 KiB"),
        (1500, "1,500 bytes"),
    ],
)
def test_bytes_are_stated_in_the_largest_whole_unit(size, text):
    assert limits.format_bytes(size) == text


def test_a_configured_file_count_is_enforced_by_checks(monkeypatch):
    # checks binds the bound at import, as do drafts and versions.
    monkeypatch.setattr(checks, "MAX_FILES", 3)
    files = [{"path": "SKILL.md", "content": SKILL}] + [
        {"path": f"{index}.txt", "content": "x"} for index in range(2)
    ]
    assert "too_many_files" not in {
        item["code"] for item in checks.run_checks(files)["items"]
    }
    files.append({"path": "2.txt", "content": "x"})
    assert {
        "code": "too_many_files",
        "severity": "error",
        "message": "Keep each skill to 3 files or fewer.",
    } in checks.run_checks(files)["items"]


def test_stored_content_is_checked_against_the_stored_bounds(monkeypatch):
    monkeypatch.setattr(checks, "MAX_FILES", 3)
    files = [{"path": "SKILL.md", "content": SKILL}] + [
        {"path": f"{index}.txt", "content": "x"} for index in range(3)
    ]
    assert "too_many_files" in {
        item["code"] for item in checks.run_checks(files)["items"]
    }
    assert "too_many_files" not in {
        item["code"] for item in checks.run_checks(files, stored=True)["items"]
    }


def test_configured_settings_reach_the_request_serializers():
    # A fresh interpreter, since the serializers bind the bounds at import.
    loaded = subprocess.run(
        [
            sys.executable,
            "-c",
            "import django; django.setup(); "
            "from model_hub.serializers import skills_context_authoring as a, "
            "skills_hub_r3 as r, skills_hub_v12 as c, skills_migration as m, "
            "skills_workflows as w; "
            "files = [{'path': f'{i}.md', 'content': 'x'} for i in range(250)]; "
            "save = c.DraftSave(data={'revision': 1, 'base_version': None, "
            "'files': files, 'description': 'Purpose', 'note': ''}); "
            "create = a.Create(data={'name': 'support', 'description': 'Purpose', "
            "'tags': [f't{i}' for i in range(25)], 'files': files}); "
            "source = {'origin': 'origin', 'project': 'project', "
            "'resource': 'source', 'revision': '1', 'digest': 'sha256:' + '0' * 64}; "
            "held = w.IntakePreviewInput(data={'source_identities': "
            "{str(i): source for i in range(55)}}); "
            "over = w.IntakePreviewInput(data={'source_identities': "
            "{str(i): source for i in range(61)}}); "
            "held.is_valid(); over.is_valid(); "
            "print(save.is_valid(), create.is_valid(), "
            "c.DraftSave().fields['files'].max_length, "
            "a.Create().fields['files'].max_length, "
            "a.Create().fields['tags'].max_length, "
            "m.LangfuseExport().fields['skills'].max_length, "
            "r.RetainedPlanAcceptance().fields['tags'].max_length, "
            "w.IntakeDecision().fields['tags'].max_length, "
            "'source_identities' in held.errors, "
            "over.errors['source_identities'][0])",
        ],
        env={
            **os.environ,
            "SKILLS_MAX_FILES": "300",
            "SKILLS_MAX_TAGS": "30",
            "SKILLS_MAX_IMPORT_SKILLS": "60",
        },
        cwd=BACKEND,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert loaded.returncode == 0, loaded.stderr
    assert loaded.stdout.splitlines()[-1] == (
        "True True 300 300 30 60 30 30 False "
        "Supply at most 60 source identities keyed by package."
    )


@pytest.mark.django_db
def test_a_lowered_bound_lets_an_author_shrink_an_over_limit_draft(
    monkeypatch, hub_skill, user, make_skill_files
):
    draft = hub_skill.drafts.get(user=user)
    over = make_skill_files(
        extra=[{"path": f"{index}.md", "content": "x"} for index in range(4)]
    )
    draft = drafts.save_draft(
        skill=hub_skill,
        user=user,
        files=over,
        note="",
        base_version=None,
        revision=draft.revision,
    )
    # The operator lowers SKILLS_MAX_FILES below the stored draft's 5 files.
    monkeypatch.setattr(drafts, "MAX_FILES", 3)
    monkeypatch.setattr(checks, "MAX_FILES", 3)
    with pytest.raises(SkillsHubError, match=r"^Use at most 3 files") as raised:
        drafts.save_draft(
            skill=hub_skill,
            user=user,
            files=over[:4],
            note="",
            base_version=None,
            revision=draft.revision,
        )
    assert raised.value.status == 413
    # Shrinking removes paths, so the stored over-limit draft is checkpointed.
    shrunk = drafts.save_draft(
        skill=hub_skill,
        user=user,
        files=over[:3],
        note="",
        base_version=None,
        revision=draft.revision,
    )
    assert shrunk.files == over[:3]
    checkpoint = HubSkillDraftCheckpoint.objects.get(skill=hub_skill)
    assert checkpoint.reason == "deletion"
    assert checkpoint.payload is not None
    assert checkpoint.payload["files"] == over


@pytest.mark.django_db
def test_a_lowered_bound_reads_then_shrinks_an_over_limit_context_draft(
    monkeypatch, principal, context_factory, publish_context
):
    files = [
        {"path": "AGENTS.md", "content": "# Standing policy\n"},
        {"path": "notes.md", "content": "Notes\n"},
        {"path": "extra.md", "content": "Extra\n"},
    ]
    context = context_factory(files=files)
    # The operator lowers SKILLS_MAX_FILES below the stored draft's 3 files.
    monkeypatch.setattr(drafts, "MAX_FILES", 2)
    monkeypatch.setattr(checks, "MAX_FILES", 2)
    draft = context.drafts.get(user_id=principal.user_id)
    compiled = get_compiled_draft(
        principal=principal, context_id=context.pk, revision=draft.revision
    )
    assert sorted(file["path"] for file in compiled.files) == [
        ".futureagi/context.json",
        "AGENTS.md",
        "extra.md",
        "notes.md",
    ]
    # Reviews report the configured-bound error that publish raises.
    blocker = {
        "code": "too_many_files",
        "severity": "error",
        "message": "Keep each skill to 2 files or fewer.",
    }
    review = review_context_release(
        principal=principal,
        context_id=context.pk,
        operation="publish",
        revision=draft.revision,
    )
    assert blocker in review["checks"]["items"]
    assert review["checks"]["summary"]["errors"] >= 1
    plan = preview_dependencies(
        principal=principal,
        context_id=context.pk,
        revision=draft.revision,
        links=[],
        refresh_skill_ids=[],
    )
    assert blocker in plan["checks"]["items"]
    # Publishing writes a new version, so it keeps the configured bound.
    with pytest.raises(SkillsHubError) as raised:
        publish_context(context)
    assert raised.value.code == "checks_failed"
    draft = context.drafts.get(user_id=principal.user_id)
    save_context_draft(
        principal=principal,
        context_id=context.pk,
        revision=draft.revision,
        base_version=draft.base_version,
        files=files[:1],
        description=draft.context_spec["description"],
        note="",
    )
    checkpoint = HubSkillDraftCheckpoint.objects.get(skill=context)
    assert checkpoint.payload is not None
    assert checkpoint.payload["files"] == files
    result = publish_context(context)
    assert result.version.number == 1


@pytest.mark.django_db
@pytest.mark.parametrize("root", ["# Standing policy\n", ""])
def test_the_draft_route_reports_an_over_limit_context_draft(
    monkeypatch, admin, context_factory, root
):
    files = [
        {"path": "AGENTS.md", "content": root},
        {"path": "notes.md", "content": "Notes\n"},
        {"path": "extra.md", "content": "Extra\n"},
    ]
    context = context_factory(files=files)
    # The operator lowers SKILLS_MAX_FILES below the stored draft's 3 files.
    monkeypatch.setattr(drafts, "MAX_FILES", 2)
    monkeypatch.setattr(checks, "MAX_FILES", 2)
    blocker = {
        "code": "too_many_files",
        "severity": "error",
        "message": "Keep each skill to 2 files or fewer.",
    }
    response = admin.get(f"/model-hub/skills/contexts/{context.pk}/draft/")
    assert response.status_code == 200, response.data
    read = response.data["result"]
    assert sorted(file["path"] for file in read["files"]) == sorted(
        file["path"] for file in files
    )
    assert blocker in read["checks"]["items"]
    assert read["checks"]["summary"]["errors"] >= 1
    if root:
        assert read["digest"] is not None
    else:
        assert read["digest"] is None
        assert "root_missing" in {item["code"] for item in read["checks"]["items"]}
        assert read["checks"]["summary"]["errors"] >= 2


@pytest.mark.django_db
def test_draft_at_owned_file_limit_can_be_read_and_repaired(
    monkeypatch, admin, context_factory
):
    # The descriptor takes a slot in the compiled tree, not in the owned files.
    monkeypatch.setattr(drafts, "MAX_FILES", 2)
    monkeypatch.setattr(checks, "MAX_FILES", 2)
    monkeypatch.setattr(checks, "STORED_MAX_FILES", 2)
    context = context_factory()
    path = f"/model-hub/skills/contexts/{context.pk}/draft/"
    files = [
        {"path": "AGENTS.md", "content": "Standing instructions"},
        {"path": "notes.md", "content": "Notes"},
    ]
    body = {
        "revision": 1,
        "base_version": None,
        "description": "Purpose",
        "note": "",
        "files": files,
    }
    saved = admin.put(path, body, format="json")
    for response in (saved, admin.get(path)):
        assert response.status_code == 200, response.data
        draft = response.data["result"]
        assert draft["revision"] == 2 and draft["digest"] is None
        assert draft["files"] == files
        assert "too_many_files" in {item["code"] for item in draft["checks"]["items"]}
    review = admin.post(path + "head-review/", {"revision": 2}, format="json")
    assert review.status_code == 422, review.data
    assert review.data["code"] == "context_closure_too_large"
    fixed = admin.put(path, {**body, "revision": 2, "files": files[:1]}, format="json")
    assert fixed.status_code == 200, fixed.data
    assert fixed.data["result"]["revision"] == 3
    assert fixed.data["result"]["digest"] is not None


@pytest.mark.django_db
def test_a_lowered_bound_refuses_to_test_an_over_limit_context_draft(
    monkeypatch, principal, context_factory
):
    files = [
        {"path": "AGENTS.md", "content": "# Standing policy\n"},
        {"path": "notes.md", "content": "Notes\n"},
        {"path": "extra.md", "content": "Extra\n"},
    ]
    context = context_factory(files=files)
    # The operator lowers SKILLS_MAX_FILES below the stored draft's 3 files.
    monkeypatch.setattr(drafts, "MAX_FILES", 2)
    monkeypatch.setattr(checks, "MAX_FILES", 2)
    draft = context.drafts.get(user_id=principal.user_id)
    compiled = get_compiled_draft(
        principal=principal, context_id=context.pk, revision=draft.revision
    )
    configuration = {
        "harness": HARNESS_VERSION,
        "candidate": {
            "kind": "draft",
            "revision": draft.revision,
            "digest": compiled.digest,
        },
        "cases": {
            "kind": "ad_hoc",
            "cases": [
                {
                    "id": str(uuid.uuid4()),
                    "title": "Refund request",
                    "source_group_id": "synthetic",
                    "prompt": "Explain the refund policy.",
                    "fixtures": [],
                    "expected_trigger": None,
                    "checks": [
                        {
                            "id": str(uuid.uuid4()),
                            "kind": "contains",
                            "critical": True,
                            "config": {"text": "refund", "case_sensitive": False},
                        }
                    ],
                    "reviewed": True,
                }
            ],
        },
        "baselines": [{"kind": "without_context"}],
        "competitors": [],
        "model": {
            "model_id": "gpt-4o-mini",
            "temperature": 0,
            "max_output_tokens": 1024,
        },
        "judge": None,
        "profile": "quick",
        "repetitions": 1,
        "limits": {"max_total_tokens": 10000, "max_estimated_cost_usd": "1.00"},
        "purpose": "regression",
        "parent_run_id": None,
    }
    # Starting a run prepares this plan under lock. A paid run keeps the
    # configured bound, as a skill draft's run does.
    with pytest.raises(SkillsHubError) as raised:
        prepare_context_test_plan(
            principal=principal,
            context_id=context.pk,
            configuration=configuration,
            lock=True,
        )
    assert raised.value.code == "checks_failed"
    assert raised.value.status == 422
    assert {
        "code": "too_many_files",
        "severity": "error",
        "message": "Keep each skill to 2 files or fewer.",
    } in raised.value.detail["items"]


@pytest.mark.django_db
def test_a_raised_bound_creates_and_saves_a_context_draft_over_200_files(
    monkeypatch, principal, context_factory
):
    # The operator raises SKILLS_MAX_FILES; drafts and checks bind it at import.
    raised = limits.derive(SimpleNamespace(SKILLS_MAX_FILES=300))
    for module in (drafts, checks):
        for name in ("MAX_FILES", "STORED_MAX_FILES"):
            monkeypatch.setattr(module, name, raised[name])
    files = [{"path": "AGENTS.md", "content": "# Standing policy\n"}] + [
        {"path": f"notes/{index}.md", "content": "Notes\n"} for index in range(249)
    ]
    context = context_factory(files=files)
    draft = context.drafts.get(user_id=principal.user_id)
    assert draft.files == files
    edited = [*files[:-1], {"path": "notes/248.md", "content": "Edited\n"}]
    saved = save_context_draft(
        principal=principal,
        context_id=context.pk,
        revision=draft.revision,
        base_version=draft.base_version,
        files=edited,
        description=draft.context_spec["description"],
        note="",
    )
    saved.refresh_from_db()
    assert len(saved.files) == 250
    assert saved.files == edited
    compiled = get_compiled_draft(
        principal=principal, context_id=context.pk, revision=saved.revision
    )
    assert len(compiled.files) == 251


def test_a_configured_import_skill_count_is_enforced_on_upload(monkeypatch):
    uploads = [("one/SKILL.md", SKILL.encode()), ("two/SKILL.md", SKILL.encode())]
    assert len(packages.parse_upload(uploads)["bundles"]) == 2
    monkeypatch.setattr(limits, "MAX_IMPORT_SKILLS", 1)
    with pytest.raises(
        SkillsHubError, match=r"^Import at most 1 skills at a time\.$"
    ) as raised:
        packages.parse_upload(uploads)
    assert raised.value.status == 413


def test_a_configured_loose_file_count_is_enforced_on_upload(monkeypatch):
    monkeypatch.setattr(limits, "MAX_LOOSE_FILES", 2)
    uploads = [("SKILL.md", SKILL.encode()), ("a.md", b"a"), ("b.md", b"b")]
    with pytest.raises(
        SkillsHubError, match=r"^Upload at most 2 loose files at a time\.$"
    ) as raised:
        packages.parse_upload(uploads)
    assert raised.value.status == 413


def test_a_configured_uncompressed_bound_is_enforced_on_upload(monkeypatch):
    monkeypatch.setattr(limits, "MAX_UNZIPPED_BYTES", MIB)
    uploads = [("SKILL.md", SKILL.encode()), ("large.md", b"x" * MIB)]
    with pytest.raises(
        SkillsHubError, match=r"^Keep the uncompressed import within 1 MiB\.$"
    ) as raised:
        packages.parse_upload(uploads)
    assert raised.value.status == 413


@pytest.mark.django_db
def test_the_limits_route_reports_the_configured_bounds(
    monkeypatch, user, organization, workspace
):
    # Test settings omit this production middleware; real-auth requests need it.
    monkeypatch.setattr(
        settings,
        "MIDDLEWARE",
        [
            "tfc.middleware.workspace_context.WorkspaceContextMiddleware",
            *settings.MIDDLEWARE,
        ],
    )
    configured = limits.derive(
        SimpleNamespace(
            SKILLS_MAX_FILES=500,
            SKILLS_MAX_FILE_BYTES=MIB,
            SKILLS_MAX_VERSION_BYTES=4 * MIB,
            SKILLS_MAX_ZIP_BYTES=20 * MIB,
            SKILLS_MAX_IMPORT_SKILLS=100,
            SKILLS_MAX_TAGS=40,
        )
    )
    for name, value in configured.items():
        monkeypatch.setattr(limits, name, value)
    key = OrgApiKey.objects.create(
        name="Skills limits reader",
        api_key=f"test-{uuid.uuid4()}",
        secret_key=f"test-{uuid.uuid4()}",
        type="user",
        user=user,
        organization=organization,
        workspace=workspace,
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    response = client.get("/model-hub/skills/limits/")
    assert response.status_code == 200, response.data
    assert response.data["result"] == {
        "max_tags": 40,
        "max_files": 500,
        "max_file_bytes": MIB,
        "max_version_bytes": 4 * MIB,
        "max_zip_bytes": 20 * MIB,
        "max_unzipped_bytes": 40 * MIB,
        "max_import_skills": 100,
        "max_loose_files": 500,
    }
