"""What an evidence import stores beyond its sources' ids. A transcript has no
source to read again, so its redacted text, cut to the import's size, is kept
until the import is deleted. Nothing unredacted is stored. A dataset import
keeps only which columns to read."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

# What an import reads: Observe sessions, calls or traces, transcripts or dataset rows.
ImportKind = Literal["session", "call", "trace", "transcript", "dataset"]
# How redaction found what it replaced: Presidio, or the basic patterns without it.
RedactionMethod = Literal["presidio", "basic"]


class StoredTurn(BaseModel):
    role: Literal["user", "agent"]
    text: str
    truncated: bool


class StoredTranscript(BaseModel):
    """One case's transcript (``EvidenceImportCase.transcript``)."""

    # The name its importer gave it, redacted.
    name: str
    turns: list[StoredTurn]
    turns_truncated: bool
    # Middle turns left out to fit; the first and last are kept.
    turns_omitted: int = Field(ge=0)
    # System and tool messages left out: only what the user and the agent said is kept.
    left_out: int = Field(ge=0)


class StoredRedaction(BaseModel):
    """What redaction replaced when the transcripts were stored
    (``EvidenceImport.redaction``)."""

    method: RedactionMethod
    # Why the method could not find everything; blank for Presidio.
    reason: str
    total: int = Field(ge=0)


class DatasetColumns(BaseModel):
    """Which of a dataset's columns its rows are read through
    (``EvidenceImport.dataset_columns``): ids, since names can be edited.
    ``conversation`` is the caller's request: JSON messages, "User:" /
    "Agent:" lines, or plain text read as one caller turn. ``account``,
    ``persona`` and ``record`` columns are the row's starting facts."""

    conversation: UUID
    labels: list[UUID]
    expected: UUID | None
    account: list[UUID] = Field(default_factory=list)
    persona: list[UUID] = Field(default_factory=list)
    record: list[UUID] = Field(default_factory=list)


# What a dataset column becomes in the scenario (the drawer's role select).
ColumnRole = Literal["request", "account", "persona", "expected", "record", "ignore"]
# The roles read as the row's starting facts, beside its labels.
FACT_ROLES: tuple[Literal["account", "persona", "record"], ...] = (
    "account",
    "persona",
    "record",
)


def columns_from_roles(roles: dict[UUID, ColumnRole]) -> DatasetColumns:
    """The columns a role map reads: one request, at most one expected outcome."""
    picked = {
        role: [column for column, given in roles.items() if given == role]
        for role in ("request", "expected", *FACT_ROLES)
    }
    return DatasetColumns(
        conversation=picked["request"][0],
        labels=[],
        expected=next(iter(picked["expected"]), None),
        account=picked["account"],
        persona=picked["persona"],
        record=picked["record"],
    )


class DraftNotes(BaseModel):
    """What the builder says of one draft (``EvidenceImportCase.draft_notes``)."""

    happened: str = ""
    assumptions: list[str] = Field(default_factory=list)


# What redaction replaces, grouped as the review counts it.
RedactedEntity = Literal[
    "names", "phone_numbers", "emails", "addresses", "account_numbers", "other"
]
