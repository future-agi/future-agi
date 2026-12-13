from __future__ import annotations

from dataclasses import dataclass


@dataclass
class EvidenceReproduceInput:
    evidence_import_id: str


@dataclass
class EvidenceReproduceLook:
    done: bool
