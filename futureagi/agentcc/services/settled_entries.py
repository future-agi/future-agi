"""The r2.1b/r2.1c/r2.1d settled-entry stream FA serves to EE (FA-8a, FA-8).

EE's receipt projector reads the organization's terminal managed-credit
settlements through FA (one-key contract r2.1b, "FA-mediated settled-entry
delivery"): ``list_entries`` answers one pinned page, ``ack`` advances the
consumer past exactly that page and hands out the next cursor, and
``recover`` starts an explicit full archival replay in a new epoch.

Rules this module keeps (each pinned by test_settled_entries_r21b.py):

- The caller is EE's service credential for one FA organization. The
  WalletSubject must name that organization and a provisioned consumer's EE
  org alias, checked before any cursor is looked up. Anything else, including
  a valid cursor of another consumer, is ``subject_mismatch``.
- ``null`` is the bootstrap cursor only; once the consumer has made progress
  it is ``cursor_required``. A page is committed (bytes, hash and expiry)
  before it is answered, and every later read of its cursor returns the same
  bytes until it expires (``cursor_expired``). An ACKed page stays readable.
- ACK names the cursor and its page id; it advances only the current
  contiguous page, all of it, and only then creates the next cursor. A wrong
  page, or a page that is not the current one, is ``ack_conflict``. A repeated
  ACK answers the original fields with ``replayed`` true.
- Cursors are never deleted: an unknown token is ``cursor_invalid``, one from
  an older epoch ``cursor_superseded``. A store or ledger outage is
  ``settled_entries_unavailable``, never an empty page or a mismatch.
- Pages hold at most SETTLED_ENTRIES_PAGE_LIMIT_R21B entries, in ascending
  per-organization sequence. A settled spend row gets its sequence the first
  time a page is built after it committed, or the first time the periodic
  publication reaches it, under the organization's feed lock, so sequences
  never change and never go backwards.
- Entries carry exactly the contract's keys (an explicit allowlist); unknown
  optional evidence (price, units, gateway report) is omitted, never null or
  zero. ``provenance.workspace`` is emitted only for the binding provisioned
  for this consumer; a row from another workspace of the org is
  ``other_workspace_or_product`` and a row with no workspace is ``unknown``.
- Every consumer is recorded at its contract revision (r2.1b by default). It
  changes only through ``set_contract_revision``, the explicit re-provisioning
  call, and a change starts a new epoch: earlier cursors are superseded and
  the consumer bootstraps again from sequence 0. A consumer found recorded at
  a revision this build does not serve is answered
  ``settled_entries_unavailable``.
- A consumer at r2.1b gets v2.1b entries only. A consumer at r2.1c (FA-8)
  gets SettledWalletEntryR21c: the same keys with the v2.1c schema, plus
  ``provenance.deployment`` ({deploymentId, revision?}) on its own workspace
  provenance when the settled call was authorised by a deployment grant. The
  subject comes only from ``deployment_provenance_for_entry``, which reads the
  stored grant of the key that made the call; without one the key is omitted,
  never null. A row whose subject is invalid
  is quarantined at publication like any other ineligible row.
- A consumer at r2.1d gets SettledWalletEntryR21d: everything r2.1c carries,
  with the v2.1d schema, plus ``provenance.key`` ({gatewayKeyId}) on its own
  workspace provenance, after ``deployment``: the gateway key the settled call
  used. It comes only from the stored request log row of that call (the same
  org-scoped ``request_id`` join as the deployment) and only when an
  AgentccAPIKey of the binding's own organization has that ``gateway_key_id``
  (a key since revoked or deleted still answers). It is the key id and nothing
  else, never a secret, prefix, name, hash or provider key id. A row with no
  logged key, a key of another organization or with no key row, or an id the
  stream's identifier rule refuses, omits the field, never null; it is never
  emitted on ``other_workspace_or_product`` or ``unknown`` provenance. r2.1b
  and r2.1c entries are byte-identical to before.
- Publication is bounded. Settled rows are published in batches of
  PUBLISH_BATCH_SIZE, each in its own short transaction, at most
  PUBLISH_MAX_BATCHES per request, resuming after a ``(created_at, id)``
  watermark. A page built while rows are still unpublished says
  ``caughtUp: false``. A row that commits late with an older ``created_at``
  is still found: each publication also sweeps the LATE_WINDOW before the
  watermark for rows without a sequence, and the periodic run (every 5
  minutes, ``publish_backlogs``) walks the whole history in slices from a
  per-feed cursor, outside the feed lock, a capped number of organizations per
  run, least recently swept first. Recovery publishes everything before it
  fences.
- A settled row the stream cannot carry (identifier outside the stream's
  rule, a negative or beyond-2^53-1 amount, a negative time) is quarantined
  before it can get a sequence: logged by reason and counted, never streamed,
  listed for operators by the consumer command. The stream continues.
- ``reservationId`` is the linked reservation when the ledger has one, and
  otherwise falls back to ``settlementId``; ``reservedMax`` is then the
  actual amount with nothing released. That is inferred, not authoritative
  linkage: a consumer treats a missing reservation join as pending.

No ledger row is written here: this module only reads the ledger and keeps
its own delivery metadata. Answers never carry credentials, raw request
content or another organization's identifiers.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from importlib import import_module as _import_module
from typing import Any

import structlog
from django.db import DatabaseError, OperationalError, ProgrammingError, transaction
from django.db.models import Exists, F, OuterRef, Q, Subquery
from django.utils import timezone

from accounts.models.organization import Organization
from agentcc.models.api_key import AgentccAPIKey
from agentcc.models.request_log import AgentccRequestLog
from agentcc.models.settled_entries import (
    AgentccSettledEntriesConsumer,
    AgentccSettledEntriesCursor,
    AgentccSettledEntriesFeed,
    AgentccSettledEntriesRecovery,
    AgentccSettledEntryQuarantine,
    AgentccSettledEntrySequence,
    SettledEntriesRevision,
)

AgentccDeploymentGrant: Any
try:
    AgentccDeploymentGrant = _import_module(
        "agentcc.models.deployment_grant"
    ).AgentccDeploymentGrant
except (ImportError, AttributeError):
    AgentccDeploymentGrant = None

logger = structlog.get_logger(__name__)

ONE_KEY_CONTRACT_REVISION_R21B = "r2.1b"
ONE_KEY_CONTRACT_REVISION_R21C = "r2.1c"
ONE_KEY_CONTRACT_REVISION_R21D = "r2.1d"
# The revisions this build serves entries for.
SERVED_REVISIONS = frozenset(
    {
        SettledEntriesRevision.R21B.value,
        SettledEntriesRevision.R21C.value,
        SettledEntriesRevision.R21D.value,
    }
)
# Bounded publication.
PUBLISH_BATCH_SIZE = 1000
PUBLISH_MAX_BATCHES = 5
LATE_WINDOW = timedelta(hours=1)
# The periodic run's late sweep reads this many ledger rows per scan, outside
# the feed lock, and resumes after them in the next scan.
LATE_SCAN_CHUNK = 20000
# One periodic run visits at most this many organizations (least recently
# swept first) and starts no further one after the budget below, which stays
# under the activity's 600 s time limit.
MAX_ORGS_PER_RUN = 50
PUBLISH_RUN_BUDGET_SECONDS = 420
# JavaScript's largest exactly representable integer: EE decodes amounts as numbers.
MAX_SAFE_INTEGER = 2**53 - 1
SETTLED_ENTRIES_PAGE_LIMIT_R21B = 100
ENTRY_SCHEMA = "omega-ee/one-key-settled-entry/v2.1b"
ENTRY_SCHEMA_R21C = "omega-ee/one-key-settled-entry/v2.1c"
ENTRY_SCHEMA_R21D = "omega-ee/one-key-settled-entry/v2.1d"
# The entry schema each served revision is answered with.
ENTRY_SCHEMAS = {
    SettledEntriesRevision.R21B.value: ENTRY_SCHEMA,
    SettledEntriesRevision.R21C.value: ENTRY_SCHEMA_R21C,
    SettledEntriesRevision.R21D.value: ENTRY_SCHEMA_R21D,
}
PAGE_SCHEMA = "omega-ee/one-key-settled-page/v2.1b"

# How long an un-ACKed page stays pinned, and a recovery stays active.
PAGE_TTL = timedelta(hours=1)
RECOVERY_TTL = timedelta(hours=24)

# The ledger kind a terminal settlement is booked as. Holds, releases, grants,
# refunds, adjustments and expiry are never settled entries.
SETTLED_KIND = "spend"
# The policy a settlement was charged under, when the row names none.
DEFAULT_POLICY_REF = "fa-managed-credits"

IDENTIFIER = re.compile(r"^[A-Za-z0-9._:/-]{1,200}$")
CURSOR = re.compile(r"^[\x20-\x7e]{1,512}$")
UINT64_MAX = 2**64 - 1

LEDGER_MODULE = "ee.usage.services.managed_credits"


class LedgerUnavailable(Exception):
    """This build has no managed-credit ledger, or it could not be read."""


@dataclass
class Refusal(Exception):
    """One closed, value-free stream refusal (SettledEntriesRefusalR21b)."""

    code: str
    status: int
    extra: dict = field(default_factory=dict)

    def body(self) -> dict:
        return {"code": self.code, "httpStatus": self.status, **self.extra}


def subject_mismatch() -> Refusal:
    return Refusal("subject_mismatch", 403)


def unavailable(applied: str = "no") -> Refusal:
    return Refusal("settled_entries_unavailable", 503, {"applied": applied})


def request_invalid() -> Refusal:
    return Refusal("settled_entries_request_invalid", 400)


def _cursor_invalid() -> Refusal:
    return Refusal("cursor_invalid", 400)


def _cursor_expired() -> Refusal:
    return Refusal("cursor_expired", 410, {"recoveryRequired": True})


def _cursor_required() -> Refusal:
    return Refusal("cursor_required", 409)


def _cursor_superseded() -> Refusal:
    return Refusal("cursor_superseded", 409)


def _ack_conflict() -> Refusal:
    return Refusal("ack_conflict", 409)


def _recovery_in_progress() -> Refusal:
    return Refusal("recovery_in_progress", 409)


def _history_unavailable() -> Refusal:
    return Refusal("recovery_history_unavailable", 503, {"recoveryRequired": True})


def _idempotency_conflict() -> Refusal:
    return Refusal("idempotency_conflict", 409)


def _source_invalid() -> Refusal:
    return Refusal("settled_entries_invalid", 502)


class _NeedPublish(Exception):
    """Internal: this read needs the ledger published first (outside its tx)."""


# --- small helpers ------------------------------------------------------------


def _now() -> datetime:
    # Whole milliseconds, so stored times equal the advertised *Ms values.
    at = timezone.now()
    return at.replace(microsecond=at.microsecond // 1000 * 1000)


def _ms(at: datetime) -> int:
    return int(at.timestamp() * 1000)


def _dumps(value) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=True)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _token() -> str:
    # Opaque and non-bearer: possession proves nothing without the credential.
    return "sec1." + secrets.token_urlsafe(32)


def _page_id() -> str:
    return "sep_" + uuid.uuid4().hex


def is_identifier(value) -> bool:
    return isinstance(value, str) and IDENTIFIER.match(value) is not None


def is_cursor(value) -> bool:
    return isinstance(value, str) and CURSOR.match(value) is not None


def _money(micros: int) -> dict:
    return {"unit": "usd_micros", "micros": micros}


class _Committing:
    """``transaction.atomic`` that tells a failed commit from a failed body.

    A database error before the body finished rolled everything back
    (applied "no", the view's default). One raised by the commit itself may
    have applied: that is ``settled_entries_unavailable`` with applied
    "unknown", so EE retries the exact same input.
    """

    def __init__(self):
        self.atomic = transaction.atomic()
        self.done = False

    def __enter__(self):
        self.atomic.__enter__()
        return self

    def __exit__(self, kind, error, trace):
        if kind is not None:
            return self.atomic.__exit__(kind, error, trace)
        try:
            return self.atomic.__exit__(None, None, None)
        except DatabaseError:
            raise unavailable("unknown") from None


def _ledger():
    """The ledger service, imported at one boundary like the wallet API."""
    import importlib

    try:
        return importlib.import_module(LEDGER_MODULE)
    except ImportError:
        raise LedgerUnavailable() from None


# --- provisioning ---------------------------------------------------------------


def provision_consumer(
    organization: Organization,
    *,
    subject_org_id: str,
    consumer_id: str,
    workspace=None,
    subject_workspace_id: str = "",
) -> AgentccSettledEntriesConsumer:
    """Provision (or return) the org's consumer for one EE org alias.

    A new consumer is recorded at r2.1b. Provisioning again with the same
    identity returns the existing row unchanged, including its revision;
    ``set_contract_revision`` is the only way to move it.
    """
    if not is_identifier(subject_org_id) or not is_identifier(consumer_id):
        raise ValueError("subject_org_id and consumer_id must be identifiers")
    if (workspace is None) != (not subject_workspace_id):
        raise ValueError("a workspace binding needs both workspace ids")
    if subject_workspace_id and not is_identifier(subject_workspace_id):
        raise ValueError("subject_workspace_id must be an identifier")
    if workspace is not None and workspace.organization_id != organization.pk:
        raise ValueError("the workspace belongs to another organization")
    with transaction.atomic():
        existing = (
            AgentccSettledEntriesConsumer.objects.select_for_update()
            .filter(organization=organization, subject_org_id=subject_org_id)
            .first()
        )
        if existing is not None:
            if existing.consumer_id != consumer_id:
                raise ValueError("this EE org alias already has another consumer")
            # The EE workspace alias is the binding's identity; the FA workspace
            # is compared only when one is named (a row saved without one may
            # carry the ambient workspace).
            if existing.subject_workspace_id != subject_workspace_id or (
                workspace is not None and existing.workspace_id != workspace.pk
            ):
                raise ValueError(
                    "this consumer is provisioned with another workspace binding"
                )
            return existing
        return AgentccSettledEntriesConsumer.objects.create(
            organization=organization,
            subject_org_id=subject_org_id,
            consumer_id=consumer_id,
            workspace=workspace,
            subject_workspace_id=subject_workspace_id,
            contract_revision=SettledEntriesRevision.R21B,
        )


def set_contract_revision(
    consumer: AgentccSettledEntriesConsumer, revision: str
) -> AgentccSettledEntriesConsumer:
    """The explicit re-provisioning call that moves a consumer's revision.

    Moving to another revision starts a new epoch: every earlier cursor is
    superseded, the checkpoint and pending page are cleared, and the consumer
    bootstraps again (null cursor) from sequence 0, so no page of one revision
    is ever answered under another. Naming the recorded revision changes nothing.
    """
    if revision not in SettledEntriesRevision.values:
        raise ValueError(f"unknown contract revision {revision!r}")
    if revision not in SERVED_REVISIONS:
        raise ValueError(f"contract revision {revision} is not served by this build")
    with transaction.atomic():
        locked = AgentccSettledEntriesConsumer.objects.select_for_update().get(
            pk=consumer.pk
        )
        if locked.contract_revision != revision:
            locked.contract_revision = revision
            locked.epoch += 1
            locked.checkpoint_sequence = 0
            locked.has_progress = False
            locked.pending_page_id = ""
            locked.pending_cursor = ""
            locked.pending_expires_at = None
            locked.pending_payload_sha256 = ""
            locked.save(
                update_fields=[
                    "contract_revision",
                    "epoch",
                    "checkpoint_sequence",
                    "has_progress",
                    "pending_page_id",
                    "pending_cursor",
                    "pending_expires_at",
                    "pending_payload_sha256",
                    "updated_at",
                ]
            )
    consumer.refresh_from_db()
    return consumer


# --- authentication ---------------------------------------------------------------


def _find_consumer(organization: Organization, subject_org_id: str):
    return (
        AgentccSettledEntriesConsumer.objects.select_for_update()
        .filter(organization=organization, subject_org_id=subject_org_id)
        .first()
    )


def _consumer(
    organization: Organization, subject: dict
) -> AgentccSettledEntriesConsumer:
    """The provisioned consumer this authenticated subject names, locked."""
    if subject["faOrgId"] != str(organization.pk):
        raise subject_mismatch()
    consumer = _find_consumer(organization, subject["orgId"])
    if consumer is None:
        raise subject_mismatch()
    if consumer.contract_revision not in SERVED_REVISIONS:
        # Never answer entries of a revision the consumer was not provisioned at.
        raise unavailable("no")
    return consumer  # type: ignore[no-any-return]


def _cursor(consumer, token: str) -> AgentccSettledEntriesCursor:
    """The consumer's cursor row for ``token``, locked, checked for epoch."""
    row = (
        AgentccSettledEntriesCursor.objects.select_for_update()
        .filter(token=token)
        .first()
    )
    if row is None:
        raise _cursor_invalid()
    if row.consumer_id != consumer.pk:
        raise subject_mismatch()
    if row.epoch < consumer.epoch:
        raise _cursor_superseded()
    return row


# --- publication order --------------------------------------------------------------


def _settled_rows(ledger, organization):
    return (
        ledger.ledger_entries(organization)
        .filter(kind=SETTLED_KIND)
        .exclude(request_id="")
    )


def deployment_provenance_for_entry(entry) -> dict | None:
    """The deployment grant a settled ledger row's call was authorised by.

    ``{"deploymentId": ..., "revision": ...}`` (``revision`` omitted when the
    grant has none) read from the stored grant, or None when the call was not
    made with a grant's key.

    The row names its call by ``request_id``; the gateway's stored request log
    for that organization and request names the key that made it
    (``api_key_id``, the gateway key id); that key owns at most one grant. A
    revoked grant, or a key since deleted, still answers: its earlier rows keep
    their deployment. Nothing comes from the request's own content, and the
    subject is returned as stored: ``_deployment`` judges it at the callers.
    """
    request_id = getattr(entry, "request_id", "")
    if not request_id:
        return None
    if _PREFETCHED in entry.__dict__:
        return entry.__dict__[_PREFETCHED]  # type: ignore[no-any-return]
    return _grant_subject(entry.organization_id, request_id)


_PREFETCHED = "_deployment_subject"
_KEY_PREFETCHED = "_gateway_key_id"


def prefetch_deployment_provenance(rows, organization_id, *, with_keys=False) -> None:
    """Resolve the deployment subject of every row in two lookups, whatever the count.

    The same rule as ``deployment_provenance_for_entry``, keyed by the row's
    ``request_id`` within ``organization_id``; each row then answers from the
    stored result. One lookup reads the request log for the whole batch, one
    reads the grants of the keys it names. With ``with_keys`` (r2.1d) one more
    reads which of those keys belong to ``organization_id``, so each row also
    answers ``gateway_key_for_entry`` from the stored result.
    """
    rows = list(rows)
    request_ids = {row.request_id for row in rows if getattr(row, "request_id", "")}
    key_of: dict[str, str] = {}
    if request_ids:
        logged = (
            AgentccRequestLog._base_manager.filter(
                organization_id=organization_id, request_id__in=request_ids
            )
            .exclude(api_key_id="")
            .order_by("deleted")
            .values_list("request_id", "api_key_id")
        )
        for request_id, api_key_id in logged:
            key_of.setdefault(request_id, api_key_id)
    subject_of: dict[str, dict] = {}
    if key_of and AgentccDeploymentGrant is not None:
        grants = AgentccDeploymentGrant.objects.filter(
            organization_id=organization_id,
            api_key__gateway_key_id__in=set(key_of.values()),
        ).values_list("api_key__gateway_key_id", "deployment_id", "revision")
        for gateway_key_id, deployment_id, revision in grants:
            if gateway_key_id in subject_of:
                continue
            subject = {"deploymentId": deployment_id}
            if revision is not None:
                subject["revision"] = revision
            subject_of[gateway_key_id] = subject
    own_keys: set[str] = set()
    if with_keys and key_of:
        own_keys = set(
            getattr(AgentccAPIKey, "unscoped_objects", AgentccAPIKey._base_manager)
            .filter(
                organization_id=organization_id,
                gateway_key_id__in=set(key_of.values()),
            )
            .values_list("gateway_key_id", flat=True)
        )
    for row in rows:
        request_id = getattr(row, "request_id", "")
        key = key_of.get(request_id)
        subject = subject_of.get(key) if key is not None else None  # type: ignore[assignment]
        row.__dict__[_PREFETCHED] = dict(subject) if subject is not None else None
        if with_keys:
            row.__dict__[_KEY_PREFETCHED] = key if key in own_keys else None


def gateway_key_for_entry(entry) -> str | None:
    """The gateway key id the settled ledger row's call used, or None.

    Read from the stored request log row of that call (``api_key_id``, within
    the row's own organization), and only when an AgentccAPIKey of that
    organization has this ``gateway_key_id``: a log row naming another
    organization's key, or a key with no row, answers None. Nothing comes from
    the request's own content, and nothing but the id is returned.
    """
    request_id = getattr(entry, "request_id", "")
    if not request_id:
        return None
    if _KEY_PREFETCHED in entry.__dict__:
        return entry.__dict__[_KEY_PREFETCHED]  # type: ignore[no-any-return]
    made_by = (
        AgentccRequestLog._base_manager.filter(
            organization_id=entry.organization_id, request_id=request_id
        )
        .exclude(api_key_id="")
        .order_by("deleted")
        .values("api_key_id")[:1]
    )
    return (
        getattr(AgentccAPIKey, "unscoped_objects", AgentccAPIKey._base_manager)
        .filter(
            organization_id=entry.organization_id,
            gateway_key_id=Subquery(made_by),
        )
        .values_list("gateway_key_id", flat=True)
        .first()
    )


def _grant_subject(organization_id, request_id: str) -> dict | None:
    """One lookup: the grant whose key made the logged call, as a subject."""
    if AgentccDeploymentGrant is None:
        return None
    made_by = (
        AgentccRequestLog._base_manager.filter(
            organization_id=organization_id, request_id=request_id
        )
        .exclude(api_key_id="")
        .order_by("deleted")
        .values("api_key_id")[:1]
    )
    grant = (
        AgentccDeploymentGrant.objects.filter(
            organization_id=organization_id,
            api_key__gateway_key_id=Subquery(made_by),
        )
        .values("deployment_id", "revision")
        .first()
    )
    if grant is None:
        return None
    subject = {"deploymentId": grant["deployment_id"]}
    if grant["revision"] is not None:
        subject["revision"] = grant["revision"]
    return subject


def _deployment(subject) -> dict | None:
    """The r2.1c DeploymentProvenanceR21c for ``subject``, or None if invalid.

    ``deploymentId`` follows the settled-entry identifier rule; ``revision`` is
    optional and a safe positive integer. Nothing else is accepted.
    """
    if not isinstance(subject, dict) or not set(subject) <= {
        "deploymentId",
        "revision",
    }:
        return None
    deployment_id = subject.get("deploymentId")
    if not is_identifier(deployment_id):
        return None
    deployment = {"deploymentId": deployment_id}
    if "revision" in subject:
        revision = subject["revision"]
        if type(revision) is not int or revision < 1 or revision > MAX_SAFE_INTEGER:
            return None
        deployment["revision"] = revision
    return deployment


def tool_request_id(key: str) -> str:
    """The requestId of a tool spend's entry: its own, never the model call's.

    EE keys receipts by (faOrgId, requestId), and one request carries a model
    call and any number of tool calls. The tool's ledger key is used as it is
    when it fits the identifier pattern, otherwise ``tool:`` and the lowercase
    sha256 hex of the key: the same on every replay and recovery."""
    if is_identifier(key):
        return key
    return "tool:" + hashlib.sha256(key.encode()).hexdigest()


def _request_id(row) -> str:
    if getattr(row, "source_kind", "") == "tool_call":
        return tool_request_id(row.idempotency_key)
    return row.request_id  # type: ignore[no-any-return]


def _ineligible(row) -> str | None:
    """Why the stream cannot carry this settled row, or None. Value-free."""
    subject = deployment_provenance_for_entry(row)
    if subject is not None and _deployment(subject) is None:
        return "deployment"
    actual = -row.amount_micros
    if not is_identifier(row.request_id) or not is_identifier(_request_id(row)):
        return "request_id"
    if not is_identifier(row.idempotency_key):
        return "settlement_id"
    if actual < 0:
        return "amount_negative"
    if actual > MAX_SAFE_INTEGER:
        return "amount_range"
    if _ms(row.occurred_at) < 0:
        return "settled_at"
    return None


def _unpublished(rows):
    """Rows with neither a sequence nor a quarantine record."""
    return rows.exclude(
        Exists(AgentccSettledEntrySequence.objects.filter(entry_id=OuterRef("id")))
    ).exclude(
        Exists(AgentccSettledEntryQuarantine.objects.filter(entry_id=OuterRef("id")))
    )


def _watermark(ledger, organization, feed):
    """The feed's publication watermark ``(created_at, id)``, or ``(None, None)``."""
    at, after_id = feed.published_created_at, feed.published_entry_id
    if at is None and feed.last_sequence > 0:
        # A feed published before watermarks existed: resume after its last row.
        last = (
            AgentccSettledEntrySequence.objects.filter(
                organization=organization, sequence=feed.last_sequence
            )
            .values_list("entry_id", flat=True)
            .first()
        )
        row = _settled_rows(ledger, organization).filter(id=last).first()
        if row is not None:
            at, after_id = row.created_at, row.id
    return at, after_id


@dataclass
class _LateScan:
    """Candidate late rows found outside the feed lock, and where to resume."""

    ids: list
    cursor: tuple  # (created_at, id) to store, or (None, None) to start over
    more: bool  # the pass has not reached the watermark yet


def _scan_late(ledger, organization) -> _LateScan | None:
    """Find unpublished rows at or before the watermark, without any lock.

    Reads one slice of at most LATE_SCAN_CHUNK ledger rows after the feed's
    sweep cursor, in ``(created_at, id)`` order, and keeps the ones with
    neither a sequence nor a quarantine record (at most PUBLISH_BATCH_SIZE).
    The cursor moves past the slice, or past the last candidate when the batch
    filled up; a slice that ends the history starts the next pass over. The
    publication re-checks the candidates under the lock, so a stale read only
    costs a skipped row, never a double sequence.
    """
    feed = AgentccSettledEntriesFeed.objects.filter(organization=organization).first()
    if feed is None:
        return None
    at, _ = _watermark(ledger, organization, feed)
    if at is None:
        return None
    rows = _settled_rows(ledger, organization).filter(created_at__lte=at)
    if feed.swept_through_created_at is not None:
        cursor_at, cursor_id = (
            feed.swept_through_created_at,
            feed.swept_through_entry_id,
        )
        rows = rows.filter(
            Q(created_at__gt=cursor_at) | Q(created_at=cursor_at, id__gt=cursor_id)
        )
    window = list(
        rows.order_by("created_at", "id").values_list("id", "created_at")[
            :LATE_SCAN_CHUNK
        ]
    )
    if not window:
        return _LateScan([], (None, None), False)
    found = list(
        _unpublished(
            _settled_rows(ledger, organization).filter(id__in=[i for i, _ in window])
        )
        .order_by("created_at", "id")
        .values_list("id", "created_at")[:PUBLISH_BATCH_SIZE]
    )
    if len(found) >= PUBLISH_BATCH_SIZE:
        last_id, last_at = found[-1]
        return _LateScan([i for i, _ in found], (last_at, last_id), True)
    last_id, last_at = window[-1]
    complete = len(window) < LATE_SCAN_CHUNK
    cursor = (None, None) if complete else (last_at, last_id)
    return _LateScan([i for i, _ in found], cursor, not complete)


def _publish_batch(
    ledger,
    organization,
    sweep: bool,
    *,
    whole_history: bool = False,
    late_scan: _LateScan | None = None,
) -> tuple[bool, bool]:
    """Publish one bounded batch under the feed lock.

    Returns ``(done, swept_full)``: ``done`` when no row is left after the
    watermark, ``swept_full`` when the late sweep filled a whole batch and
    should run again. ``whole_history`` sweeps every unpublished row at or
    before the watermark, not only LATE_WINDOW; recovery uses it, scanning
    under the lock. ``late_scan`` (the periodic run) hands in candidates found
    outside the lock: only they are re-checked here, and the sweep cursor
    moves with the batch.
    """
    AgentccSettledEntriesFeed.objects.get_or_create(organization=organization)
    feed = AgentccSettledEntriesFeed.objects.select_for_update().get(
        organization=organization
    )
    rows = _settled_rows(ledger, organization).only(
        "id",
        "created_at",
        "request_id",
        "idempotency_key",
        "source_kind",
        "amount_micros",
        "occurred_at",
    )
    at, after_id = _watermark(ledger, organization, feed)
    fresh = rows
    if at is not None:
        fresh = fresh.filter(Q(created_at__gt=at) | Q(created_at=at, id__gt=after_id))
    # A watermark resumed from a feed published before watermarks existed can
    # stand before rows that already have a sequence: never sequence twice.
    fresh = fresh.exclude(
        Exists(AgentccSettledEntrySequence.objects.filter(entry_id=OuterRef("id")))
    )
    batch = list(fresh.order_by("created_at", "id")[:PUBLISH_BATCH_SIZE])
    late = []
    if late_scan is not None:
        if late_scan.ids:
            late = list(
                _unpublished(rows.filter(id__in=late_scan.ids))
                .exclude(id__in=[row.id for row in batch])
                .order_by("created_at", "id")[:PUBLISH_BATCH_SIZE]
            )
        feed.swept_through_created_at, feed.swept_through_entry_id = late_scan.cursor
    elif sweep and at is not None:
        behind = rows.filter(created_at__lte=at)
        if not whole_history:
            behind = behind.filter(created_at__gte=at - LATE_WINDOW)
        late = list(
            _unpublished(behind)
            .exclude(id__in=[row.id for row in batch])
            .order_by("created_at", "id")[:PUBLISH_BATCH_SIZE]
        )
    eligible, refused = [], {}
    prefetch_deployment_provenance(late + batch, organization.pk)
    for row in late + batch:
        reason = _ineligible(row)
        if reason is None:
            eligible.append(row.id)
        else:
            refused[row.id] = reason
    if refused:
        AgentccSettledEntryQuarantine.objects.bulk_create(
            [
                AgentccSettledEntryQuarantine(
                    organization=organization, entry_id=entry_id, reason=reason
                )
                for entry_id, reason in refused.items()
            ],
            ignore_conflicts=True,
        )
        # Reasons and a count only: the offending values are never logged.
        logger.warning(
            "settled_entries_quarantined",
            organization=str(organization.pk),
            count=len(refused),
            reasons=sorted(set(refused.values())),
        )
    if eligible:
        linked = _reservations(eligible)
        start = feed.last_sequence
        if start + len(eligible) > UINT64_MAX:
            raise _source_invalid()
        AgentccSettledEntrySequence.objects.bulk_create(
            AgentccSettledEntrySequence(
                organization=organization,
                entry_id=entry_id,
                sequence=start + n,
                # Frozen at publication: replay and recovery never change it.
                reservation_id=linked.get(entry_id, ""),
            )
            for n, entry_id in enumerate(eligible, start=1)
        )
        feed.last_sequence = start + len(eligible)
    if batch:
        feed.published_created_at = batch[-1].created_at
        feed.published_entry_id = batch[-1].id
    feed.save(
        update_fields=[
            "last_sequence",
            "published_created_at",
            "published_entry_id",
            "swept_through_created_at",
            "swept_through_entry_id",
        ]
    )
    swept_full = len(late) >= PUBLISH_BATCH_SIZE or (
        late_scan is not None and late_scan.more
    )
    return len(batch) < PUBLISH_BATCH_SIZE, swept_full


def publish_backlog(
    ledger,
    organization,
    *,
    bounded: bool = True,
    whole_history: bool | None = None,
    periodic: bool = False,
) -> bool:
    """Publish settled rows in short transactions; True when nothing is left.

    ``bounded`` stops after PUBLISH_MAX_BATCHES, leaving the rest to the next
    request; recovery publishes everything before it fences.

    Live reads sweep only LATE_WINDOW behind the watermark, so their work stays
    bounded. Recovery (``bounded=False``) sweeps the whole history for rows
    without a sequence, so a row whose commit lagged by more than LATE_WINDOW
    is published at the latest by the next recovery, or by the periodic
    ``publish_backlogs`` run (``periodic=True``), which walks the whole history
    in slices: it finds its candidates outside the feed lock and resumes from
    the feed's sweep cursor, so a run's work does not grow with the history.
    """
    if whole_history is None:
        whole_history = not bounded
    batches, sweep = 0, True
    while True:
        if bounded and batches >= PUBLISH_MAX_BATCHES:
            return False
        scan = _scan_late(ledger, organization) if periodic and sweep else None
        with transaction.atomic():
            done, swept_full = _publish_batch(
                ledger,
                organization,
                sweep=sweep and not periodic,
                whole_history=whole_history,
                late_scan=scan,
            )
        batches += 1
        sweep = swept_full
        if done and not swept_full:
            return True


def _is_missing_relation(exc: Exception) -> bool:
    """Whether a database error says a table does not exist yet (the code was
    rolled out before its migration), as opposed to any other failure."""
    cause = exc.__cause__ or exc
    state = getattr(cause, "sqlstate", None) or getattr(cause, "pgcode", None)
    if state is not None:
        return bool(state == "42P01")
    message = str(exc).lower()
    return "relation" in message and "does not exist" in message


def publish_backlogs() -> dict:
    """Publish provisioned consumers' backlogs: the periodic run.

    Organizations with a consumer are visited least recently swept first (a
    feed never visited first), at most MAX_ORGS_PER_RUN per run, and no further
    one starts after PUBLISH_RUN_BUDGET_SECONDS, so a high-pk organization is
    reached in a later run instead of starving behind a slow one. Each visit is
    one bounded publication (at most PUBLISH_MAX_BATCHES batches, each in its
    own transaction under the feed lock, as a live read does) whose late sweep
    walks the history in slices from the feed's cursor, finding candidates
    outside the lock. A row that committed later than LATE_WINDOW is therefore
    published within a pass of runs instead of waiting for a recovery.
    Idempotent: a published or quarantined row is never touched again. One
    organization's failure never stops the others. Logs and returns counts only.
    """
    ledger = _ledger()
    counts = {
        "organizations": 0,
        "published": 0,
        "pending": 0,
        "errors": 0,
        "deferred": 0,
    }
    try:
        org_ids = list(
            AgentccSettledEntriesConsumer.objects.values_list(
                "organization_id", flat=True
            ).distinct()
        )
        swept = Subquery(
            AgentccSettledEntriesFeed.objects.filter(
                organization=OuterRef("pk")
            ).values("last_swept_at")[:1]
        )
        organizations = list(
            Organization.objects.filter(pk__in=org_ids)
            .annotate(last_swept=swept)
            .order_by(F("last_swept").asc(nulls_first=True), "pk")[:MAX_ORGS_PER_RUN]
        )
    except (ProgrammingError, OperationalError) as exc:
        if not _is_missing_relation(exc):
            raise
        logger.warning(
            "settled_entries_publish_skipped",
            reason="tables_missing",
            error_type=type(exc).__name__,
        )
        return {"skipped": True, "reason": "tables_missing"}
    started = time.monotonic()
    visited = 0
    for organization in organizations:
        if visited and time.monotonic() - started >= PUBLISH_RUN_BUDGET_SECONDS:
            break
        visited += 1
        before = _high_water(organization)
        try:
            done = publish_backlog(ledger, organization, bounded=True, periodic=True)
        except Exception:
            logger.exception(
                "settled_entries_publish_failed", organization=str(organization.pk)
            )
            counts["errors"] += 1
        else:
            counts["organizations"] += 1
            counts["published"] += _high_water(organization) - before
            if not done:
                counts["pending"] += 1
        AgentccSettledEntriesFeed.objects.update_or_create(
            organization=organization, defaults={"last_swept_at": _now()}
        )
    counts["deferred"] = len(org_ids) - visited
    logger.info("settled_entries_backlog_published", **counts)
    return counts


def _high_water(organization) -> int:
    feed = AgentccSettledEntriesFeed.objects.filter(organization=organization).first()
    return feed.last_sequence if feed is not None else 0


def _with_publication(organization, work, *, bounded: bool):
    """Run ``work(published)`` in one transaction, publishing first if it asks.

    ``published`` is None on the first try and a bool (the backlog is fully
    published) on the retry. Publication runs outside the transaction in
    bounded batches of its own, so no request holds the consumer and feed
    locks across a long history.
    """
    published = None
    for _ in range(2):
        try:
            with _Committing():
                return work(published)
        except _NeedPublish:
            published = publish_backlog(_ledger(), organization, bounded=bounded)
    raise _source_invalid()


def _history_complete(ledger, organization, through: int) -> bool:
    """Every published row up to ``through`` is still in the ledger."""
    published = AgentccSettledEntrySequence.objects.filter(
        organization=organization, sequence__lte=through
    )
    ids = published.values("entry_id")
    present = _settled_rows(ledger, organization).filter(id__in=ids).count()
    return present == published.count()  # type: ignore[no-any-return]


# --- entries ---------------------------------------------------------------------------


def _reservations(entry_ids) -> dict:
    """Authoritative reservation linkage for gateway-metered settlements."""
    try:
        from ee.usage.models import ManagedReservation
    except ImportError:
        return {}
    rows = ManagedReservation.objects.filter(
        receipt__entry_id__in=entry_ids
    ).values_list("receipt__entry_id", "id")
    return {entry_id: str(reservation_id) for entry_id, reservation_id in rows}


def _policy_ref(row) -> str:
    for candidate in (row.price_catalog_version, row.policy_version):
        if is_identifier(candidate):
            return candidate  # type: ignore[no-any-return]
    return DEFAULT_POLICY_REF


def _provenance(row, consumer) -> dict:
    """Workspace provenance only for this consumer's own provisioned binding."""
    bound = consumer.workspace_id is not None and consumer.subject_workspace_id
    if row.workspace_id is None:
        return {"kind": "unknown"}
    evidence = f"fa-ledger-entry:{row.id}"
    if bound and row.workspace_id == consumer.workspace_id:
        provenance = {
            "kind": "workspace",
            "binding": {
                "orgId": consumer.subject_org_id,
                "faOrgId": str(consumer.organization_id),
                "workspaceId": consumer.subject_workspace_id,
                "faWorkspaceId": str(consumer.workspace_id),
            },
            "evidenceRef": evidence,
        }
        if consumer.contract_revision in (
            ONE_KEY_CONTRACT_REVISION_R21C,
            ONE_KEY_CONTRACT_REVISION_R21D,
        ):
            # r2.1c only, and only from the grant's FA-side stored subject;
            # without one the key is omitted, never null.
            subject = deployment_provenance_for_entry(row)
            if subject is not None:
                deployment = _deployment(subject)
                if deployment is None:
                    # Quarantined at publication; changed since: never emitted.
                    raise _source_invalid()
                provenance["deployment"] = deployment
        if consumer.contract_revision == ONE_KEY_CONTRACT_REVISION_R21D:
            # r2.1d only, after ``deployment``: the key id from the call's own
            # log row, vouched for by a key of this organization.
            gateway_key_id = gateway_key_for_entry(row)
            if gateway_key_id is not None and is_identifier(gateway_key_id):
                provenance["key"] = {"gatewayKeyId": gateway_key_id}
        return provenance
    if bound:
        return {"kind": "other_workspace_or_product", "evidenceRef": evidence}
    return {"kind": "unknown"}


def _entry(row, sequence: int, consumer, reservation_id: str | None) -> dict:
    """One SettledWalletEntryR21b (or R21c, R21d), built from an explicit allowlist.

    ``reservationId`` is the reservation linked at publication; with none it
    uses ``settlementId`` as a fallback (inferred, not authoritative linkage).
    """
    actual = -row.amount_micros
    settlement_id = row.idempotency_key
    reservation_id = reservation_id or settlement_id
    if (
        actual < 0
        or actual > MAX_SAFE_INTEGER
        or not is_identifier(row.request_id)
        or not is_identifier(settlement_id)
        or not is_identifier(reservation_id)
    ):
        raise _source_invalid()
    settled_at = _ms(row.occurred_at)
    if settled_at < 0:
        raise _source_invalid()
    return {
        "schema": ENTRY_SCHEMAS[consumer.contract_revision],
        "faOrgId": str(consumer.organization_id),
        "requestId": _request_id(row),
        "entryId": str(row.id),
        "sequence": str(sequence),
        "reservationId": reservation_id,
        "settlementId": settlement_id,
        "settledAtMs": settled_at,
        # FA's ledger books the settled amount only: no larger hold is
        # recorded for it, so nothing beyond the actual was reserved or released.
        "reservedMax": _money(actual),
        "actual": _money(actual),
        "released": _money(0),
        "chargePolicy": {"mode": "charged", "policyRef": _policy_ref(row)},
        "provenance": _provenance(row, consumer),
    }


def _entries(ledger, consumer, after: int, through: int | None) -> tuple[list, bool]:
    """Up to one page of entries after ``after`` (and up to ``through``)."""
    sequences = AgentccSettledEntrySequence.objects.filter(
        organization_id=consumer.organization_id, sequence__gt=after
    )
    if through is not None:
        sequences = sequences.filter(sequence__lte=through)
    window = list(
        sequences.order_by("sequence").values_list(
            "entry_id", "sequence", "reservation_id"
        )[: SETTLED_ENTRIES_PAGE_LIMIT_R21B + 1]
    )
    more = len(window) > SETTLED_ENTRIES_PAGE_LIMIT_R21B
    window = window[:SETTLED_ENTRIES_PAGE_LIMIT_R21B]
    ids = [entry_id for entry_id, _, _ in window]
    rows = {
        row.id: row
        for row in _settled_rows(ledger, consumer.organization).filter(id__in=ids)
    }
    if len(rows) != len(ids):
        raise _source_invalid()
    prefetch_deployment_provenance(
        rows.values(),
        consumer.organization_id,
        with_keys=consumer.contract_revision == ONE_KEY_CONTRACT_REVISION_R21D,
    )
    entries = [
        _entry(rows[entry_id], sequence, consumer, reservation_id)
        for entry_id, sequence, reservation_id in window
    ]
    return entries, not more


# --- pages -----------------------------------------------------------------------------


def _pin_page(
    ledger,
    consumer,
    cursor: AgentccSettledEntriesCursor,
    published: bool | None,
) -> str:
    """Build, commit and return the page answered for a fresh cursor.

    A live page needs the backlog published first (``published`` is None until
    it was): the read is retried after publication, which may be partial.
    """
    now = _now()
    recovery = cursor.recovery
    if recovery is not None:
        high_water = recovery.covers_through_sequence
        entries, caught_up = _entries(
            ledger, consumer, cursor.after_sequence, high_water
        )
        mode = {
            "kind": "recovery",
            "recoveryId": recovery.recovery_id,
            "coversThroughSequence": str(recovery.covers_through_sequence),
        }
        # Recovery page state stays pinned until the advertised recovery expiry.
        expires = recovery.expires_at
        if expires <= now:
            raise _cursor_expired()
    else:
        if published is None:
            raise _NeedPublish()
        high_water = _high_water(consumer.organization)
        entries, caught_up = _entries(
            ledger, consumer, cursor.after_sequence, high_water
        )
        # Rows still unpublished are not behind this page: it is not the end.
        caught_up = caught_up and published
        mode = {"kind": "live"}
        expires = now + PAGE_TTL
    through = int(entries[-1]["sequence"]) if entries else cursor.after_sequence
    page_id = _page_id()
    page = {
        "schema": PAGE_SCHEMA,
        "subject": {
            "orgId": consumer.subject_org_id,
            "faOrgId": str(consumer.organization_id),
        },
        "consumer": {"consumerId": consumer.consumer_id},
        "pageId": page_id,
        "cursor": cursor.token,
        "mode": mode,
        "entries": entries,
        "afterSequence": str(cursor.after_sequence),
        "throughSequence": str(through),
        "highWaterSequence": str(max(high_water, through)),
        "caughtUp": caught_up,
        "createdAtMs": _ms(now),
        "expiresAtMs": _ms(expires),
    }
    payload = _dumps(page)
    digest = _sha256(payload)
    cursor.page_id = page_id
    cursor.through_sequence = through
    cursor.caught_up = caught_up
    cursor.page_payload = payload
    cursor.payload_sha256 = digest
    cursor.expires_at = expires
    cursor.binding_sha256 = _binding(consumer)
    cursor.save(
        update_fields=[
            "binding_sha256",
            "page_id",
            "through_sequence",
            "caught_up",
            "page_payload",
            "payload_sha256",
            "expires_at",
        ]
    )
    consumer.pending_page_id = page_id
    consumer.pending_cursor = cursor.token
    consumer.pending_expires_at = expires
    consumer.pending_payload_sha256 = digest
    consumer.save(
        update_fields=[
            "pending_page_id",
            "pending_cursor",
            "pending_expires_at",
            "pending_payload_sha256",
            "updated_at",
        ]
    )
    return payload


def _binding(consumer) -> str:
    """What a pinned page's bytes depend on; a replay under another is refused."""
    return _sha256(
        _dumps(
            [
                str(consumer.organization_id),
                consumer.subject_org_id,
                consumer.consumer_id,
                str(consumer.workspace_id or ""),
                consumer.subject_workspace_id,
                consumer.contract_revision,
            ]
        )
    )


def _pinned(cursor: AgentccSettledEntriesCursor, consumer) -> str:
    if cursor.binding_sha256 != _binding(consumer):
        raise subject_mismatch()
    if _sha256(cursor.page_payload) != cursor.payload_sha256:
        raise _source_invalid()
    return cursor.page_payload


def list_entries(organization: Organization, subject: dict, token: str | None) -> str:
    """The page for ``token`` (or the bootstrap page for None), as JSON text."""

    def work(published):
        consumer = _consumer(organization, subject)
        if token is None:
            if consumer.has_progress:
                raise _cursor_required()
            cursor = (
                AgentccSettledEntriesCursor.objects.select_for_update()
                .filter(consumer=consumer, epoch=consumer.epoch, bootstrap=True)
                .first()
            )
            if cursor is None:
                cursor = AgentccSettledEntriesCursor.objects.create(
                    consumer=consumer,
                    token=_token(),
                    epoch=consumer.epoch,
                    bootstrap=True,
                    after_sequence=0,
                )
        else:
            cursor = _cursor(consumer, token)
        if cursor.page_payload:
            if cursor.acked_at is None and _now() >= cursor.expires_at:  # type: ignore[operator]
                raise _cursor_expired()
            return _pinned(cursor, consumer)
        return _pin_page(_ledger(), consumer, cursor, published)

    return _with_publication(organization, work, bounded=True)  # type: ignore[no-any-return]


# --- ACK ---------------------------------------------------------------------------------


def _replayed(payload: str) -> str:
    answer = json.loads(payload)
    answer["replayed"] = True
    return _dumps(answer)


def ack(organization: Organization, subject: dict, token: str, page_id: str) -> str:
    """ACK exactly the page ``page_id`` of ``token``; the ACK result as JSON."""
    with _Committing():
        consumer = _consumer(organization, subject)
        cursor = _cursor(consumer, token)
        if not cursor.page_id or cursor.page_id != page_id:
            owner = (
                AgentccSettledEntriesCursor.objects.filter(page_id=page_id)
                .values_list("consumer_id", flat=True)
                .first()
            )
            if owner is not None and owner != consumer.pk:
                raise subject_mismatch()
            raise _ack_conflict()
        if cursor.acked_at is not None:
            _pinned(cursor, consumer)
            return _replayed(cursor.ack_payload)
        now = _now()
        if now >= cursor.expires_at:  # type: ignore[operator]
            raise _cursor_expired()
        if cursor.after_sequence != consumer.checkpoint_sequence:
            raise _ack_conflict()
        _pinned(cursor, consumer)

        through = cursor.through_sequence
        recovery = cursor.recovery
        progress = {"kind": "none"}
        next_mode = AgentccSettledEntriesCursor.Mode.LIVE
        next_recovery = None
        if recovery is not None:
            covers = str(recovery.covers_through_sequence)
            if cursor.caught_up:
                recovery.completed_at = now
                recovery.save(update_fields=["completed_at"])
                progress = {
                    "kind": "complete",
                    "recoveryId": recovery.recovery_id,
                    "coversThroughSequence": covers,
                }
                # Live again, strictly after the captured fence.
                through = max(through, recovery.covers_through_sequence)  # type: ignore[type-var]
            else:
                progress = {
                    "kind": "replaying",
                    "recoveryId": recovery.recovery_id,
                    "coversThroughSequence": covers,
                }
                next_mode = AgentccSettledEntriesCursor.Mode.RECOVERY
                next_recovery = recovery
        following = AgentccSettledEntriesCursor.objects.create(  # type: ignore[misc]
            consumer=consumer,
            token=_token(),
            epoch=consumer.epoch,
            mode=next_mode,
            recovery=next_recovery,
            after_sequence=through,
        )
        answer = {
            "pageId": cursor.page_id,
            "cursor": cursor.token,
            "nextCursor": following.token,
            "ackedThroughSequence": str(cursor.through_sequence),
            "ackedAtMs": _ms(now),
            "recovery": progress,
            "replayed": False,
        }
        payload = _dumps(answer)
        cursor.acked_at = now
        cursor.ack_payload = payload
        cursor.save(update_fields=["acked_at", "ack_payload"])
        consumer.checkpoint_sequence = through  # type: ignore[assignment]
        consumer.has_progress = True
        consumer.pending_page_id = ""
        consumer.pending_cursor = ""
        consumer.pending_expires_at = None
        consumer.pending_payload_sha256 = ""
        consumer.save(
            update_fields=[
                "checkpoint_sequence",
                "has_progress",
                "pending_page_id",
                "pending_cursor",
                "pending_expires_at",
                "pending_payload_sha256",
                "updated_at",
            ]
        )
        return payload


# --- recovery ----------------------------------------------------------------------------


def recover(
    organization: Organization, subject: dict, recovery_id: str, reason: dict
) -> str:
    """Start (or replay) one explicit full archival replay; its answer as JSON."""
    fingerprint = _sha256(
        json.dumps({"recoveryId": recovery_id, "reason": reason}, sort_keys=True)
    )

    def work(published):
        consumer = _consumer(organization, subject)
        existing = AgentccSettledEntriesRecovery.objects.filter(
            consumer=consumer, recovery_id=recovery_id
        ).first()
        if (
            existing is None
            and AgentccSettledEntriesRecovery.objects.filter(
                recovery_id=recovery_id, consumer__organization=organization
            )
            .exclude(consumer=consumer)
            .exists()
        ):
            # Another consumer's recovery: not this subject's to replay.
            raise subject_mismatch()
        if existing is not None:
            if existing.input_sha256 != fingerprint:
                raise _idempotency_conflict()
            if existing.epoch < consumer.epoch:
                raise _cursor_superseded()
            return _replayed(existing.response_payload)

        now = _now()
        active = AgentccSettledEntriesRecovery.objects.filter(
            consumer=consumer, epoch=consumer.epoch, completed_at__isnull=True
        ).first()
        if active is not None and now < active.expires_at:
            raise _recovery_in_progress()
        if reason["kind"] == "cursor_expired":
            cursor = _cursor(consumer, reason["cursor"])
            expired = cursor.acked_at is None and (
                (cursor.page_payload and now >= cursor.expires_at)  # type: ignore[operator]
                or (
                    not cursor.page_payload
                    and cursor.recovery is not None
                    and now >= cursor.recovery.expires_at
                )
            )
            if not expired:
                raise request_invalid()

        if published is None:
            raise _NeedPublish()
        ledger = _ledger()
        fence = _high_water(organization)
        if not _history_complete(ledger, organization, fence):
            raise _history_unavailable()

        consumer.epoch += 1
        consumer.checkpoint_sequence = 0
        consumer.has_progress = True
        consumer.pending_page_id = ""
        consumer.pending_cursor = ""
        consumer.pending_expires_at = None
        consumer.pending_payload_sha256 = ""
        consumer.save(
            update_fields=[
                "epoch",
                "checkpoint_sequence",
                "has_progress",
                "pending_page_id",
                "pending_cursor",
                "pending_expires_at",
                "pending_payload_sha256",
                "updated_at",
            ]
        )
        expires = now + RECOVERY_TTL
        token = _token()
        answer = {
            "recoveryId": recovery_id,
            "cursor": token,
            "replayFromSequence": "0",
            "coversThroughSequence": str(fence),
            "createdAtMs": _ms(now),
            "expiresAtMs": _ms(expires),
            "replayed": False,
        }
        payload = _dumps(answer)
        recovery = AgentccSettledEntriesRecovery.objects.create(
            consumer=consumer,
            recovery_id=recovery_id,
            input_sha256=fingerprint,
            epoch=consumer.epoch,
            covers_through_sequence=fence,
            response_payload=payload,
            created_at=now,
            expires_at=expires,
        )
        AgentccSettledEntriesCursor.objects.create(
            consumer=consumer,
            token=token,
            epoch=consumer.epoch,
            mode=AgentccSettledEntriesCursor.Mode.RECOVERY,
            recovery=recovery,
            after_sequence=0,
        )
        return payload

    return _with_publication(organization, work, bounded=False)  # type: ignore[no-any-return]
