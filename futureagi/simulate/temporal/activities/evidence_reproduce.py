from __future__ import annotations

from temporalio import activity

from simulate.temporal.activities.hosted_runner import _run_db
from simulate.temporal.types.evidence_reproduce import (
    EvidenceReproduceInput,
    EvidenceReproduceLook,
)


@activity.defn(name="advance_evidence_reproduce")
async def advance_evidence_reproduce(
    input: EvidenceReproduceInput,
) -> EvidenceReproduceLook:
    from simulate.services.evidence_reproduce import advance_reproduce

    done = await _run_db(advance_reproduce, input.evidence_import_id)
    return EvidenceReproduceLook(done=done)
