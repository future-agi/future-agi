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
from model_hub.services.skills_hub import checks, limits, packages
from model_hub.services.skills_hub.errors import SkillsHubError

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
