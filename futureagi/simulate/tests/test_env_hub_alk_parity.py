"""Cross-repo parity: complete_env_hub_job accepts real ALK certifier output."""

from __future__ import annotations

import json
import tarfile
from pathlib import Path

import pytest
from django.test import override_settings

from simulate.models import EnvHubVersion, HostedHarnessJob
from simulate.models.env_hub import EnvHubCertification
from simulate.services.env_hub import preview as preview_service
from simulate.services.env_hub.certification import (
    CertifierExitCode,
    complete_env_hub_job,
    start_certification_job,
)
from simulate.tests.test_env_hub_complete import (  # noqa: F401 - pytest fixtures
    PLATFORM_CALLBACK_URL,
    _create_pending_version,
    _create_publisher,
    org_and_workspace,
    release_archives,
)

pytestmark = pytest.mark.django_db

# Real `python -m fi.alk.harness.env_certify --package P --output O` output for the ALK python
# template with [splits] train = 3, test = 0 (train-only, so no held-out content) and
# ALK_E2B_TEMPLATE_BUILD_ID=alk-parity-fixture-build. Regenerate it the same way when ALK changes
# its certifier output.
ALK_CERTIFY_OUTPUT = (
    Path(__file__).parent / "fixtures" / "alk_env_certify_output.tar.gz"
)
ALK_FIXTURE_BUILD_ID = "alk-parity-fixture-build"


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    ALK_E2B_TEMPLATE_REFERENCE=f"alk-hosted:{ALK_FIXTURE_BUILD_ID}",
    ALK_E2B_TEMPLATE_BUILD_ID=ALK_FIXTURE_BUILD_ID,
)
def test_complete_accepts_real_alk_certifier_output(
    org_and_workspace,  # noqa: F811
    release_archives,  # noqa: F811
    tmp_path: Path,
) -> None:
    with tarfile.open(ALK_CERTIFY_OUTPUT) as archive:
        archive.extractall(tmp_path, filter="data")
    output_dir = tmp_path / "out"
    certificate = json.loads((output_dir / "certificate.json").read_text())
    preview = json.loads((output_dir / "preview.json").read_text())
    # The real output has every release as a dir and a tar.gz, and a count-only withheld summary.
    assert (output_dir / "suite").is_dir()
    assert (output_dir / "suite_release.tar.gz").is_file()
    assert set(preview) == {"tasks", "withheld"}

    organization, workspace = org_and_workspace
    version = _create_pending_version(
        publisher=_create_publisher(organization, handle="acme"),
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
    )
    EnvHubVersion.objects.filter(id=version.id).update(
        package_digest=certificate["package"]["digest"]
    )
    version.refresh_from_db()
    job = start_certification_job(version, dispatch=False)

    settled = complete_env_hub_job(
        job, output_dir, exit_code=CertifierExitCode.CERTIFIED
    )

    assert settled.failure is None
    assert settled.state == HostedHarnessJob.State.COMPLETED
    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.CERTIFIED.value
    assert version.environment_digest == certificate["releases"]["environment"]
    assert version.suite_digest == certificate["releases"]["suite"]
    assert version.preview == {"tasks": preview["tasks"]}
    assert version.suite_release is not None
    assert [persona["scenario_key"] for persona in version.suite_release.personas] == [
        "train-000",
        "train-001",
        "train-002",
    ]
    assert version.public_suite_release is not None


def test_preview_accepts_count_only_withheld_and_refuses_task_content() -> None:
    withheld = {
        "test_tasks": 2,
        "kinds": ["held-out tasks"],
        "answer_exposure": "withheld",
    }
    assert preview_service.validate_preview({"tasks": [], "withheld": withheld}) == {
        "tasks": []
    }
    with pytest.raises(preview_service.PreviewValidationError):
        preview_service.validate_preview(
            {"tasks": [], "withheld": {**withheld, "tasks": [{"id": "test-000"}]}}
        )
    with pytest.raises(preview_service.PreviewValidationError):
        preview_service.validate_preview({"tasks": [], "withheld": 2})
