"""Stand in for the builder behind an evidence import's drafting batches.

``e2e/lib/simulate-seed.ts`` copies this file into the stack's backend container and
runs it there. The stack starts no builder sandbox, so this does what a finished
builder turn reports, through the platform's own services. The operation is chosen by
``SEED_OPERATION``:

``land_batch``
    The builder finished the import's drafting batch and saved one scenario per case:
    the turn's end is recorded as the runtime records it, the save goes through
    ``evidence_drafts.land`` (the landing a finished turn's checkpoint reaches), and the
    settled batch is forgotten as the forget activity does, which starts the next batch
    unless drafting was stopped. The sandbox start's placeholder claim is aged to its
    deadline first: the stack's starter never returns a sandbox.

Prints one JSON line.
"""

import json
import os
import sys
import uuid


def land_batch(evidence_import):
    from django.utils import timezone

    from simulate.models import (
        EvidenceImportCase,
        HostedHarnessConversationEvent,
        HostedHarnessConversationLease,
        HostedHarnessConversationMessage,
    )
    from simulate.services import evidence_drafts
    from simulate.services.harness_versioning import archives, drafts

    job_id = evidence_import.drafting_job_id
    if job_id is None:
        raise RuntimeError("the import has no batch drafting")
    command = HostedHarnessConversationMessage.no_workspace_objects.get(
        conversation__job_id=job_id,
        role="user",
        payload___origin=evidence_drafts.ORIGIN,
    )
    conversation = command.conversation
    environment = evidence_import.environment
    cases = list(
        EvidenceImportCase.objects.filter(
            id__in=command.payload["_case_ids"],
            status=EvidenceImportCase.Status.QUEUED,
        ).order_by("position", "variant")
    )
    # The builder's save: the environment as it is, plus a scenario under each case's key.
    sides = drafts.edit_sides(environment)
    tree = {**sides["suite"], **sides["environment"]}
    index = json.loads(tree["scenarios.json"])
    for case in cases:
        # The builder names a new scenario by the key it is told, and its folder too.
        key = evidence_drafts.scenario_key_for(case)
        document = {
            "name": key,
            "scenario_key": key,
            "persona": {"name": f"caller of {key}"},
            "instruction": "ask where the parcel is",
            "solution": [{"tool": "lookup_order", "arguments": {}}],
            "sub_goals": ["looked_up"],
            "max_turns": 6,
        }
        index.append(document)
        tree[f"scenarios/{key}/scenario.json"] = json.dumps(document).encode()
        tree[f"scenarios/{key}/ready.py"] = b"def ready(world):\n    return True\n"
    tree["scenarios.json"] = json.dumps(index).encode()
    # The turn's end, as the runtime's events ingest stores it.
    HostedHarnessConversationMessage.no_workspace_objects.filter(id=command.id).update(
        state=HostedHarnessConversationMessage.State.COMPLETED
    )
    HostedHarnessConversationEvent.no_workspace_objects.create(
        event_id=f"evt-{uuid.uuid4()}",
        conversation=conversation,
        sequence=conversation.event_acked_through + 1,
        kind="turn_completed",
        payload={"command_message_id": str(command.id), "outcome": "success"},
        digest="sha256:" + "0" * 64,
        emitted_at=timezone.now(),
    )
    evidence_drafts.land(environment, conversation, archives.pack_archive(tree), command)
    # The turn's sandbox start never returns a sandbox on this stack (the seeded agent's
    # repository is not reachable), and forget keeps a starter's placeholder claim until
    # its deadline. Time is planted, not waited out: the claim's deadline is now, so
    # forget drops it by its own rule.
    HostedHarnessConversationLease._base_manager.filter(
        conversation=conversation, provider_ref__startswith="pending:"
    ).update(expires_at=timezone.now())
    evidence_drafts.forget(str(evidence_import.id), str(job_id))
    drafted = EvidenceImportCase.objects.filter(
        id__in=[case.id for case in cases], status=EvidenceImportCase.Status.DRAFTED
    )
    return {"drafted": sorted(str(one) for one in drafted.values_list("id", flat=True))}


def main():
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
    import django

    django.setup()
    from simulate.models import EvidenceImport

    evidence_import = EvidenceImport.no_workspace_objects.select_related(
        "environment"
    ).get(id=os.environ["SEED_IMPORT_ID"])
    operation = os.environ["SEED_OPERATION"]
    if operation == "land_batch":
        seeded = land_batch(evidence_import)
    else:
        raise ValueError(f"unknown SEED_OPERATION {operation!r}")
    sys.stdout.write(json.dumps(seeded) + "\n")


if __name__ == "__main__":
    main()
