"""Tests for the `import_upstream_env` Django management command."""

from __future__ import annotations

import io
import json
from typing import Any
from unittest.mock import patch

import pytest
from django.core.management import CommandError, call_command
from django.test import override_settings

from simulate.management.commands.import_upstream_env import (
    Command,
    parse_upstream_ref,
)
from simulate.models.env_hub_upstream import (
    EnvHubUpstreamPin,
    UpstreamEcosystem,
    UpstreamPinState,
    UpstreamSourceKind,
    UpstreamStorageTier,
)
from simulate.services.env_hub.importers import register_materializer
from simulate.services.env_hub.importers.contracts import (
    Ecosystem,
    SourceKind,
    UpstreamErrorCode,
    UpstreamIndexError,
)
from simulate.services.env_hub.importers.materialize import (
    SandboxMaterializer,
    deterministic_workflow_id,
)
from simulate.services.env_hub.importers.warm import WarmSummary

pytestmark = pytest.mark.django_db

VALID_SHA = "d" * 40


def test_parse_upstream_ref_valid_and_fail_closed() -> None:
    hf_ref = parse_upstream_ref(
        f"hf://datasets/FineEnvs/code-bench@{VALID_SHA}#tasks/v1",
        ecosystem="harbor",
    )
    assert hf_ref.ecosystem is Ecosystem.HARBOR
    assert hf_ref.source_kind is SourceKind.HF_DATASET
    assert hf_ref.repo == "FineEnvs/code-bench"
    assert hf_ref.revision == VALID_SHA
    assert hf_ref.subpath == "tasks/v1"

    gh_ref = parse_upstream_ref(
        f"gh://PrimeIntellect-ai/verifiers@{VALID_SHA}#environments/math",
        ecosystem="verifiers",
    )
    assert gh_ref.source_kind is SourceKind.GITHUB
    assert gh_ref.ecosystem is Ecosystem.VERIFIERS

    with pytest.raises(UpstreamIndexError) as floating_exc:
        parse_upstream_ref("hf://datasets/FineEnvs/code-bench@main")
    assert floating_exc.value.code is UpstreamErrorCode.FLOATING_REF

    with pytest.raises(UpstreamIndexError) as traversal_exc:
        parse_upstream_ref(f"gh://org/repo@{VALID_SHA}#../escape")
    assert traversal_exc.value.code is UpstreamErrorCode.PATH_UNSAFE


def test_command_is_allowlisted_as_operator_startup_mutation() -> None:
    from model_hub.apps import OPERATOR_STARTUP_MUTATION_COMMANDS

    assert "import_upstream_env" in OPERATOR_STARTUP_MUTATION_COMMANDS


def test_command_requires_at_least_one_action() -> None:
    with pytest.raises(CommandError):
        call_command("import_upstream_env")


@override_settings(ENV_HUB_UPSTREAM_IMPORT=True)
def test_command_pin_dry_run_and_live_json() -> None:
    ref_str = f"hf://datasets/FineEnvs/cmd-sample@{VALID_SHA}"

    dry_out = io.StringIO()
    call_command(
        "import_upstream_env",
        "--pin",
        ref_str,
        "--ecosystem",
        "harbor",
        "--featured",
        "--license",
        "Apache-2.0",
        "--dry-run",
        "--json",
        stdout=dry_out,
    )
    dry_payload = json.loads(dry_out.getvalue())
    assert dry_payload["dry_run"] is True
    assert dry_payload["pin"]["tier"] == int(UpstreamStorageTier.FEATURED)
    assert EnvHubUpstreamPin.objects.filter(repo="FineEnvs/cmd-sample").count() == 0

    live_out = io.StringIO()
    call_command(
        "import_upstream_env",
        "--pin",
        ref_str,
        "--ecosystem",
        "harbor",
        "--featured",
        "--license",
        "Apache-2.0",
        "--json",
        stdout=live_out,
    )
    live_payload = json.loads(live_out.getvalue())
    assert live_payload["pin"]["created"] is True
    assert live_payload["pin"]["tier"] == int(UpstreamStorageTier.FEATURED)
    pin = EnvHubUpstreamPin.objects.get(repo="FineEnvs/cmd-sample", revision=VALID_SHA)
    assert pin.featured is True
    assert pin.state == UpstreamPinState.POINTER
    assert pin.pointer_version is not None

    # Reclassifies pin.tier when --license changes on an existing pin.
    reclass_out = io.StringIO()
    call_command(
        "import_upstream_env",
        "--pin",
        ref_str,
        "--ecosystem",
        "harbor",
        "--featured",
        "--license",
        "CC-BY-NC-4.0",
        "--json",
        stdout=reclass_out,
    )
    reclass_payload = json.loads(reclass_out.getvalue())
    assert reclass_payload["pin"]["created"] is False
    assert reclass_payload["pin"]["tier"] == int(UpstreamStorageTier.BYO)
    pin.refresh_from_db()
    assert pin.tier == UpstreamStorageTier.BYO
    assert pin.featured is False


@override_settings(ENV_HUB_UPSTREAM_IMPORT=True)
def test_command_pin_rejects_empty_unknown_and_proprietary_licenses() -> None:
    ref_str = f"hf://datasets/FineEnvs/bad-lic@{VALID_SHA}"
    for bad_license in ("", "GPL-3.0", "LicenseRef-Proprietary", "proprietary"):
        args = ["import_upstream_env", "--pin", ref_str, "--ecosystem", "harbor"]
        if bad_license:
            args.extend(["--license", bad_license])
        with pytest.raises(CommandError, match="LICENSE_REFUSED"):
            call_command(*args)


@override_settings(ENV_HUB_UPSTREAM_IMPORT=True)
def test_command_pin_non_commercial_license_forces_tier3_byo() -> None:
    out = io.StringIO()
    call_command(
        "import_upstream_env",
        "--pin",
        f"hf://datasets/FineEnvs/nc-only@{VALID_SHA}",
        "--ecosystem",
        "harbor",
        "--featured",
        "--license",
        "CC-BY-NC-4.0",
        "--json",
        stdout=out,
    )
    payload = json.loads(out.getvalue())
    assert payload["pin"]["tier"] == int(UpstreamStorageTier.BYO)
    assert payload["pin"]["featured"] is False


def test_command_materialize_invokes_materializer_and_respects_dry_run() -> None:
    pin = EnvHubUpstreamPin.objects.create(
        ecosystem=UpstreamEcosystem.HARBOR,
        source_kind=UpstreamSourceKind.HF_DATASET,
        repo="FineEnvs/cmd-mat",
        revision=VALID_SHA,
        tier=UpstreamStorageTier.LONG_TAIL,
        state=UpstreamPinState.POINTER,
        upstream_license_spdx="Apache-2.0",
    )

    started: list[str] = []
    register_materializer(
        SandboxMaterializer(workflow_starter=lambda _p, wf: (started.append(wf) or wf))
    )
    try:
        with override_settings(ENV_HUB_UPSTREAM_IMPORT=True):
            with patch(
                "simulate.services.env_hub.importers.materialize.ee_gating.is_oss",
                return_value=False,
            ):
                dry_out = io.StringIO()
                call_command(
                    "import_upstream_env",
                    "--materialize",
                    str(pin.id),
                    "--dry-run",
                    "--json",
                    stdout=dry_out,
                )
                dry_data = json.loads(dry_out.getvalue())
                assert dry_data["materialize"]["would_materialize"] is True
                assert started == []

                live_out = io.StringIO()
                call_command(
                    "import_upstream_env",
                    "--materialize",
                    f"hf://datasets/FineEnvs/cmd-mat@{VALID_SHA}",
                    "--ecosystem",
                    "harbor",
                    "--json",
                    stdout=live_out,
                )
                live_data = json.loads(live_out.getvalue())
    finally:
        register_materializer(None)

    assert live_data["materialize"]["workflow_id"] == deterministic_workflow_id(pin)
    assert len(started) == 1
    pin.refresh_from_db()
    assert pin.state == UpstreamPinState.MATERIALIZING


def test_command_warm_calls_reconcile_tier1_warm_cache() -> None:
    fake_summary = WarmSummary(top_n=10, dry_run=True)
    out = io.StringIO()
    with patch(
        "simulate.management.commands.import_upstream_env.reconcile_tier1_warm_cache",
        return_value=fake_summary,
    ) as mock_reconcile:
        call_command(
            "import_upstream_env",
            "--warm",
            "--top-n",
            "10",
            "--dry-run",
            "--json",
            stdout=out,
        )

    mock_reconcile.assert_called_once_with(top_n=10, dry_run=True)
    payload = json.loads(out.getvalue())
    assert payload["warm"]["top_n"] == 10
    assert payload["warm"]["dry_run"] is True


def test_command_discover_uses_injected_hook_or_fails_loud() -> None:
    cmd = Command()
    called: list[dict[str, Any]] = []

    def fake_discover(**kwargs: Any) -> dict[str, int]:
        called.append(kwargs)
        return {"discovered": 3, "indexed": 2}

    cmd.discover_fn = fake_discover
    out = io.StringIO()
    call_command(
        cmd,
        "--discover",
        "--ecosystem",
        "harbor",
        "--featured",
        "--dry-run",
        "--json",
        stdout=out,
    )
    assert called == [{"ecosystem": "harbor", "featured": True, "dry_run": True}]
    data = json.loads(out.getvalue())
    assert data["discover"] == {"discovered": 3, "indexed": 2}

    with patch(
        "simulate.management.commands.import_upstream_env._load_default_discover_fn",
        return_value=None,
    ):
        with pytest.raises(CommandError, match="indexer"):
            call_command("import_upstream_env", "--discover")
