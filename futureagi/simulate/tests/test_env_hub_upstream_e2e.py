"""Wave 2 end-to-end integration tests wiring Track E importers, 3-tier engine, and Hub MCP."""

from __future__ import annotations

import json

import pytest
from django.test import Client, override_settings

from accounts.models.user import User
from simulate.models.env_hub import EnvHubEntryStatus
from simulate.models.env_hub_upstream import (
    EnvHubUpstreamPin,
    UpstreamPinHealth,
    UpstreamPinState,
    UpstreamStorageTier,
)
from simulate.services.env_hub.importers.contracts import (
    Ecosystem,
    HeadResult,
    HeadStatus,
    SourceKind,
    UpstreamProbe,
    UpstreamRef,
)
from simulate.services.env_hub.importers.indexer import index_probe
from simulate.services.env_hub.importers.refresh import run_health_checks

SHA_T1 = "1" * 40
SHA_T2 = "2" * 40
SHA_T3 = "3" * 40


class _StubMaterializer:
    def __init__(self) -> None:
        self.requested: list[str] = []

    def request(self, pin: EnvHubUpstreamPin) -> str:
        wf_id = f"env-hub-import:stub:{pin.id}"
        self.requested.append(str(pin.id))
        return wf_id


class _StubSource:
    def __init__(self, heads: dict[str, HeadResult]) -> None:
        self._heads = heads

    def discover(self):
        return iter(())

    def head(self, ref: UpstreamRef) -> HeadResult:
        return self._heads.get(ref.repo, HeadResult(status=HeadStatus.HEALTHY))


@pytest.mark.django_db
@override_settings(ENV_HUB_PUBLIC_API=True, ENV_HUB_UPSTREAM_IMPORT=True)
def test_track_e_full_lifecycle_tiers_and_mcp_over_mounted_urls() -> None:
    mat = _StubMaterializer()

    # 1. Index Tier 1 (featured Apache-2.0), Tier 2 (long-tail MIT), Tier 3 (BYO CC-BY-NC-4.0)
    pin_t1 = index_probe(
        UpstreamProbe(
            ref=UpstreamRef(Ecosystem.HARBOR, SourceKind.HF_DATASET, "FineEnvs/t1-demo", SHA_T1),
            card_license="Apache-2.0",
            featured=True,
            title="Tier 1 Harbor Demo",
            summary="Featured Harbor tasks.",
            domain="coding",
        ),
        materializer=mat,
    )
    pin_t2 = index_probe(
        UpstreamProbe(
            ref=UpstreamRef(Ecosystem.SKYRL_VERL, SourceKind.HF_DATASET, "NovaSky-AI/t2-demo", SHA_T2),
            card_license="MIT",
            featured=False,
            title="Tier 2 SkyRL Demo",
            summary="Long-tail SkyRL tasks.",
            domain="math",
        ),
        materializer=mat,
    )
    pin_t3 = index_probe(
        UpstreamProbe(
            ref=UpstreamRef(Ecosystem.NEMO_GYM, SourceKind.HF_DATASET, "nvidia/t3-nc-demo", SHA_T3),
            card_license="CC-BY-NC-4.0",
            featured=False,
            title="Tier 3 BYO Demo",
            summary="Non-commercial pointer only.",
            domain="math",
        ),
        materializer=mat,
    )

    assert pin_t1.tier == UpstreamStorageTier.FEATURED
    assert str(pin_t1.id) in mat.requested  # Tier 1 eagerly requested
    assert pin_t2.tier == UpstreamStorageTier.LONG_TAIL
    assert pin_t2.state == UpstreamPinState.POINTER
    assert pin_t3.tier == UpstreamStorageTier.BYO
    assert pin_t3.sealed_version is None
    assert pin_t3.pointer_version is not None
    assert pin_t3.pointer_version.byo_only is True
    assert pin_t3.pointer_version.commercial_safe is False
    assert pin_t3.pointer_version.object_key == ""
    assert pin_t3.pointer_version.published_at is not None  # Decision 2: public BYO pointer!

    client = Client()

    # 2. Mounted Streamable HTTP MCP endpoint discovers all 3 via tools/call search_environments
    init_resp = client.post(
        "/simulate/api/hub/public/mcp/",
        data=json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "e2e-test", "version": "1.0"},
                },
            }
        ),
        content_type="application/json",
    )
    assert init_resp.status_code == 200
    assert init_resp.json()["result"]["serverInfo"]["name"] == "futureagi-env-hub"

    search_resp = client.post(
        "/simulate/api/hub/public/mcp/",
        data=json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "search_environments", "arguments": {"q": "Demo"}},
            }
        ),
        content_type="application/json",
    )
    assert search_resp.status_code == 200
    structured = search_resp.json()["result"]["structuredContent"]
    assert structured["total"] >= 3
    by_ref = {e["ref"]: e for e in structured["entries"]}
    t3_ref = f"@upstream/{pin_t3.pointer_version.entry.name}"
    assert t3_ref in by_ref
    assert by_ref[t3_ref]["hosting"] == "byo_only"

    # 3. Prepare endpoint requires auth and refuses Tier 3 with 409 BYO_ONLY (zero server bytes)
    anon_prep_t3 = client.post(
        f"/simulate/api/hub/environments/upstream/{pin_t3.pointer_version.entry.name}/prepare/",
        data=json.dumps({}),
        content_type="application/json",
    )
    assert anon_prep_t3.status_code in (401, 403)

    from rest_framework.test import APIClient

    e2e_user = User.objects.create(
        email="e2e-prepare@example.com", name="E2E User", is_active=True
    )
    auth_client = APIClient()
    auth_client.force_authenticate(user=e2e_user)
    prep_t3 = auth_client.post(
        f"/simulate/api/hub/environments/upstream/{pin_t3.pointer_version.entry.name}/prepare/",
        data={},
        format="json",
    )
    assert prep_t3.status_code == 409

    # 4. Health check tombstones Tier 3 gone -> unlisted, Tier 1 stays listed
    from datetime import timedelta
    from django.utils import timezone as _tz

    summary = run_health_checks(
        _StubSource(
            {
                "FineEnvs/t1-demo": HeadResult(status=HeadStatus.GONE, detail="repo_404"),
                "NovaSky-AI/t2-demo": HeadResult(status=HeadStatus.HEALTHY),
                "nvidia/t3-nc-demo": HeadResult(status=HeadStatus.GONE, detail="repo_404"),
            }
        ),
        cutoff=_tz.now() + timedelta(hours=1),
        max_tombstone_ratio=1.0,
    )
    assert summary.checked == 3
    pin_t1.refresh_from_db()
    pin_t3.refresh_from_db()
    assert pin_t1.health == UpstreamPinHealth.GONE
    assert pin_t1.pointer_version.entry.status == EnvHubEntryStatus.LISTED
    assert pin_t3.pointer_version.entry.status == EnvHubEntryStatus.UNLISTED
