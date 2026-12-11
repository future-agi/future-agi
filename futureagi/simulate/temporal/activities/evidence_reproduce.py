from __future__ import annotations

from asgiref.sync import sync_to_async
from temporalio import activity

from simulate.temporal.types.evidence_reproduce import (
    EvidenceReproduceInput,
    EvidenceReproduceLook,
)


@activity.defn(name="advance_evidence_reproduce")
async def advance_evidence_reproduce(
    input: EvidenceReproduceInput,
) -> EvidenceReproduceLook:
    from simulate.services.evidence_reproduce import advance_reproduce

    done = await sync_to_async(advance_reproduce, thread_sensitive=True)(
        input.evidence_import_id
    )
    return EvidenceReproduceLook(done=done)
