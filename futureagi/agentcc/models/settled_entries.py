"""State of the r2.1b settled-entry stream FA serves to EE (FA-8a).

EE reads the organization's terminal managed-credit settlements through FA,
one page at a time, and acknowledges each page before it may read the next
(one-key contract r2.1b, "FA-mediated settled-entry delivery"). These rows
hold everything that stream needs to stay exact across retries and restarts:

- ``AgentccSettledEntriesConsumer``: one provisioned consumer (one durable
  receipt projector on EE's side), bound to one FA organization and the EE
  org alias that calls for it. It records the contract revision it was
  provisioned at, its epoch, its acked-through checkpoint and its pending
  page. Request bodies never choose a consumer: the authenticated subject does.
- ``AgentccSettledEntriesFeed`` and ``AgentccSettledEntrySequence``: the per
  organization publication order. A settled spend row gets the next sequence
  the first time a page is built after it committed, so a sequence never
  changes and no later row can appear below an already published one.
- ``AgentccSettledEntriesCursor``: every cursor ever issued, with the page it
  was answered with, its expiry and its ACK. Rows are never deleted, so an
  expired or superseded cursor is told apart from an unknown one.
- ``AgentccSettledEntriesRecovery``: one explicit full-replay recovery.
"""

import uuid

from django.db import models

from accounts.models import Organization
from accounts.models.workspace import Workspace


class SettledEntriesRevision(models.TextChoices):
    R21B = "r2.1b"
    R21C = "r2.1c"
    R21D = "r2.1d"


class AgentccSettledEntriesConsumer(models.Model):
    """One provisioned settled-entries consumer for one FA organization."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="+"
    )
    # WalletSubject.orgId: the EE org alias this consumer answers to.
    subject_org_id = models.CharField(max_length=200)
    consumer_id = models.CharField(max_length=200, unique=True)
    # Recorded at provisioning; moving to r2.1c or r2.1d is an explicit re-provision.
    contract_revision = models.CharField(
        max_length=8,
        choices=SettledEntriesRevision.choices,
        default=SettledEntriesRevision.R21B,
    )
    # The one workspace binding this consumer may be told about. Both or none.
    workspace = models.ForeignKey(
        Workspace, on_delete=models.SET_NULL, related_name="+", null=True, blank=True
    )
    subject_workspace_id = models.CharField(max_length=200, blank=True, default="")
    epoch = models.PositiveIntegerField(default=1)
    checkpoint_sequence = models.BigIntegerField(default=0)
    has_progress = models.BooleanField(default=False)
    pending_page_id = models.CharField(max_length=64, blank=True, default="")
    pending_cursor = models.CharField(max_length=128, blank=True, default="")
    pending_expires_at = models.DateTimeField(null=True, blank=True)
    pending_payload_sha256 = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "agentcc_settled_entries_consumer"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "subject_org_id"],
                name="agentcc_settled_consumer_one_per_subject",
            ),
        ]

    def __str__(self):
        return f"settled-entries consumer {self.consumer_id} ({self.contract_revision})"


class AgentccSettledEntriesFeed(models.Model):
    """The organization's publication counter; locked to assign sequences."""

    organization = models.OneToOneField(
        Organization, on_delete=models.CASCADE, primary_key=True, related_name="+"
    )
    last_sequence = models.BigIntegerField(default=0)
    # Publication watermark: the ledger row (created_at, id) the last batch
    # ended at. Publication resumes after it instead of scanning every row.
    published_created_at = models.DateTimeField(null=True, blank=True)
    published_entry_id = models.UUIDField(null=True, blank=True)
    # The periodic late sweep's resumable cursor: the ledger row (created_at,
    # id) the last scanned slice ended at. Null means the next pass starts
    # from the oldest row.
    swept_through_created_at = models.DateTimeField(null=True, blank=True)
    swept_through_entry_id = models.UUIDField(null=True, blank=True)
    # When the periodic run last visited this feed; the run takes the least
    # recently visited organizations first (never visited sorts first).
    last_swept_at = models.DateTimeField(null=True, blank=True, db_index=True)

    class Meta:
        db_table = "agentcc_settled_entries_feed"


class AgentccSettledEntryQuarantine(models.Model):
    """A settled ledger row the stream cannot carry (never streamed).

    The row has no sequence. Only the reason is kept, never the offending
    value; operators list these through the consumer command.
    """

    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="+"
    )
    entry_id = models.UUIDField(unique=True)
    reason = models.CharField(max_length=32)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "agentcc_settled_entry_quarantine"
        indexes = [
            models.Index(
                fields=["organization", "created_at"], name="agentcc_settled_quar_org"
            ),
        ]


class AgentccSettledEntrySequence(models.Model):
    """One settled ledger row's place in its organization's publication order."""

    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="+"
    )
    # The ledger entry's id. Not a foreign key: the ledger is optional (ee).
    entry_id = models.UUIDField(unique=True)
    sequence = models.BigIntegerField()
    # The reservation linked when the row was published, or "" (settlementId).
    reservation_id = models.CharField(max_length=200, blank=True, default="")

    class Meta:
        db_table = "agentcc_settled_entry_sequence"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "sequence"],
                name="agentcc_settled_sequence_unique",
            ),
        ]


class AgentccSettledEntriesRecovery(models.Model):
    """One explicit full archival replay a consumer asked for."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    consumer = models.ForeignKey(
        AgentccSettledEntriesConsumer, on_delete=models.CASCADE, related_name="+"
    )
    recovery_id = models.CharField(max_length=200)
    input_sha256 = models.CharField(max_length=64)
    epoch = models.PositiveIntegerField()
    covers_through_sequence = models.BigIntegerField()
    response_payload = models.TextField()
    created_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "agentcc_settled_entries_recovery"
        constraints = [
            models.UniqueConstraint(
                fields=["consumer", "recovery_id"],
                name="agentcc_settled_recovery_unique",
            ),
        ]


class AgentccSettledEntriesCursor(models.Model):
    """One issued cursor, its pinned page and its ACK. Never deleted."""

    class Mode(models.TextChoices):
        LIVE = "live"
        RECOVERY = "recovery"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    consumer = models.ForeignKey(
        AgentccSettledEntriesConsumer, on_delete=models.CASCADE, related_name="+"
    )
    token = models.CharField(max_length=128, unique=True)
    epoch = models.PositiveIntegerField()
    mode = models.CharField(max_length=8, choices=Mode.choices, default=Mode.LIVE)
    recovery = models.ForeignKey(
        AgentccSettledEntriesRecovery,
        on_delete=models.CASCADE,
        related_name="+",
        null=True,
        blank=True,
    )
    bootstrap = models.BooleanField(default=False)
    after_sequence = models.BigIntegerField()
    page_id = models.CharField(max_length=64, blank=True, default="", db_index=True)
    through_sequence = models.BigIntegerField(null=True, blank=True)
    caught_up = models.BooleanField(default=False)
    page_payload = models.TextField(blank=True, default="")
    payload_sha256 = models.CharField(max_length=64, blank=True, default="")
    binding_sha256 = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    acked_at = models.DateTimeField(null=True, blank=True)
    ack_payload = models.TextField(blank=True, default="")

    class Meta:
        db_table = "agentcc_settled_entries_cursor"
        indexes = [
            models.Index(
                fields=["consumer", "epoch", "bootstrap"],
                name="agentcc_settled_cursor_boot",
            ),
        ]
