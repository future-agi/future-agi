"""Seed a built agent composition for the Extend E2E flow (SIM-E2E-126).

``e2e/flows/simulate/composition-extend.spec.ts`` copies this script into the stack's
backend container and runs it there. It uploads a two-scenario suite release and its
environment's world archive, composes our own hosted agent with the suite through
``create_hosted_agent_composition`` and marks the composition built, as its build does.

Prints one JSON line.
"""

from __future__ import annotations

import gzip
import io
import json
import os
import re
import tarfile


def _targz(files: dict[str, bytes]) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as archive:
        for name, body in sorted(files.items()):
            info = tarfile.TarInfo(name)
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))
    return gzip.compress(raw.getvalue(), mtime=0)


def main() -> None:
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
    import django

    django.setup()

    import hashlib

    from accounts.models import Organization
    from accounts.models.workspace import Workspace
    from simulate.models import (
        HarnessEnvironmentRelease,
        HarnessSuiteRelease,
        HostedHarnessJob,
    )
    from simulate.services import harness_releases

    organization = Organization.objects.get(id=os.environ["SEED_ORG_ID"])
    workspace = Workspace.objects.get(id=os.environ["SEED_WORKSPACE_ID"])
    suffix = os.environ["SEED_SUFFIX"]
    slug = re.sub(r"[^a-z0-9_]", "_", suffix.lower())
    keys = ["refund_request", "order_status"]

    def digest(tag: str) -> str:
        return "sha256:" + hashlib.sha256(f"{tag}-{suffix}".encode()).hexdigest()

    environment = HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=organization,
        digest=digest("e2e-extend-env"),
        name=f"retail_{slug}",
        object_key=f"harness-releases/{organization.id}/environment/e2e-extend-{slug}.tar.gz",
        manifest={},
        tools=[{"name": "get_order", "description": "Look up an order", "parameters": {}}],
        policy={},
    )
    harness_releases.upload_release_archive(environment.object_key, _targz({}))
    suite_key = f"harness-releases/{organization.id}/suite/e2e-extend-{slug}.tar.gz"
    harness_releases.upload_release_archive(
        suite_key,
        _targz(
            {
                f"scenarios/{key}/scenario.json": json.dumps(
                    {"name": key, "tests": f"tests {key}"}
                ).encode()
                for key in keys
            }
        ),
    )
    suite = HarnessSuiteRelease.no_workspace_objects.create(
        organization=organization,
        digest=digest("e2e-extend-suite"),
        name=f"retail_base_{slug}",
        environment=environment,
        object_key=suite_key,
        manifest={
            "scenarios": [
                {"key": key, "path": f"scenarios/{key}", "origin": "base"} for key in keys
            ]
        },
        personas=[
            {
                "scenario_key": key,
                "scenario_name": f"Use case of {key}",
                "name": "Gareth",
                "situation": f"Wants {key}",
                "outcome": "Done",
            }
            for key in keys
        ],
    )
    composition = harness_releases.create_hosted_agent_composition(
        organization,
        workspace,
        suite=suite,
        name=f"Desk {suffix}",
        instructions="Help customers with their orders.",
        model="vertex_ai/gemini-3.7-flash",
        idempotency_key=f"e2e-extend-{suffix}",
    )
    # Its build is not part of this flow: the composition is marked built, as a finished build
    # leaves it, so Extend has a built composition to add to.
    composition.state = HostedHarnessJob.State.COMPLETED
    composition.save(update_fields=["state"])
    metadata = (composition.payload or {}).get("metadata") or {}
    print(
        json.dumps(
            {
                "jobId": str(composition.id),
                "hasAuthoringSnapshot": bool(metadata.get("authoring_object_key")),
                "isComposition": bool(metadata.get("release_composition")),
            }
        )
    )


if __name__ == "__main__":
    main()
