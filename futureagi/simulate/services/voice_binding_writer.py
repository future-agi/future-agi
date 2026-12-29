"""Plan against a locked pre-edit tuple; publish its row and snapshot together."""

from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from django.conf import settings
from django.db import transaction
from django.db.models import OuterRef, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone

from simulate.models import AgentDefinition, AgentVersion
from simulate.models.agent_definition import ProviderCredentials
from simulate.services.agent_definition import (
    SERVER_URL_CHANGE_NEEDS_SECRETS,
    CredentialsNeedReentry,
    clear_moved_endpoint_keys,
    fresh_endpoint_key,
    is_masked,
    pinned_endpoint,
    refuse_moved_endpoint_key,
    same_endpoint,
)
from simulate.services.types.agent_definition import ProviderCredentialsInput
from simulate.services.voice_binding import (
    CURRENT,
    MARKER,
    RETELL_COPY_BASE,
    STORAGE,
    Reason,
    Refused,
    Source,
    check_mask,
    lock_source,
    locked_version,
    logical,
    marker,
    read_secret,
    scope_matches,
    workspace_scope_q,
)
from tfc.routers import primary_required

MESSAGES = {
    Reason.SOURCE: "The selected agent version was not found.",
    Reason.OWNER: "These credentials belong to another version. Enter them again.",
    Reason.AMBIGUOUS: "Enter the provider, assistant ID and API key again.",
    Reason.KEY: "Enter the provider API key.",
    Reason.TARGET: "Enter the assistant ID.",
    Reason.UNREADABLE: "The saved API key can't be read. Enter it again.",
    Reason.MASK: "The saved API key doesn't match. Enter it again.",
    Reason.MOVED: "Enter the API key again to change the provider or assistant.",
}


def refuse(reason, message=None):
    raise CredentialsNeedReentry(message or MESSAGES[reason], reason.value)


def reentry_enforced():
    """Off by default: unstamped history keeps today's Save behaviour."""
    return bool(getattr(settings, "VOICE_CREDENTIAL_REENTRY_ENFORCED", False))


def writer_source(agent, selection=CURRENT, *, workspace=None, lock_siblings=False):
    """Select under the definition lock, never default an explicit bad selection."""
    if lock_siblings:
        # Activation and the edit switch also update sibling snapshots/statuses.
        # Not the related manager: the request's workspace filter must not hide one.
        siblings = AgentVersion.no_workspace_objects.using("default").filter(
            agent_definition_id=agent.pk
        )
        list(siblings.only("pk").select_for_update(of=("self",)).order_by("pk"))
    version = locked_version(agent, selection)
    if version is None and selection is not CURRENT:
        refuse(Reason.SOURCE)
    if version and not scope_matches(version, agent.organization_id, workspace):
        refuse(Reason.OWNER)
    return lock_source(agent, version)


def definitions_for_edit(*, organization_id, workspace):
    # The subqueries see the PostgreSQL statement snapshot, before any wait on
    # the definition lock. An omitted source can re-plan, but not fork twice.
    # The definition is scoped by the explicit organization and workspace, not by
    # the request's workspace filter. Its edit base is chosen over every version,
    # exactly as locked_version() chooses it.
    versions = (
        AgentVersion.no_workspace_objects.using("default")
        .filter(agent_definition_id=OuterRef("pk"))
        .order_by("-version_number")
    )
    return (
        AgentDefinition.no_workspace_objects.using("default")
        .filter(organization_id=organization_id)
        .filter(workspace_scope_q(workspace, organization_id))
        .annotate(
            edit_base_id=Coalesce(
                Subquery(versions.filter(status="active").values("pk")[:1]),
                Subquery(versions.values("pk")[:1]),
            )
        )
        .select_for_update(of=("self",))
    )


def _destination_change(source, *, copying, fresh, message=None):
    """Plan a distinct write target; do not save anything until validation finishes."""
    if not fresh:
        refuse(Reason.MOVED, message)
    if copying or source.version is None:
        return None  # The caller is already creating a new version.
    if (
        source.version.pk != source.agent.edit_base_id
        or source.version != locked_version(source.agent)
    ):
        refuse(Reason.MOVED)
    from simulate.services.harness_agent_versions import next_version_number

    # Current means highest active version. activate() would rewrite the parent
    # (and all siblings); publishing a higher active version leaves pins intact.
    return AgentVersion(
        agent_definition=source.agent,
        organization_id=source.agent.organization_id,
        workspace_id=source.agent.workspace_id,
        version_number=next_version_number(source.agent.pk),
        commit_message="Update voice destination",
        status=AgentVersion.StatusChoices.ACTIVE,
    )


def _value(value):
    return (value or "").strip()


def _fresh(value):
    return bool(value) and not is_masked(value) and not value.startswith("enc::")


def _recorded_owner(row):
    """Whether ``row`` is owned by a version whose side row a build recorded (live
    or deleted). A copy never takes such a row's key: no request of this writer is
    the build made from it."""
    if row is None or not row.agent_version_id:
        return False
    from simulate.services.harness_agent_versions import _recorded_version

    return _recorded_version(row.agent_version_id)


def _secret(incoming, row, *, secret=False):
    if _fresh(incoming):
        return incoming
    if incoming and not is_masked(incoming):
        refuse(Reason.UNREADABLE)
    raw = (row.api_secret if secret else row.api_key) if row else ""
    if raw:
        plain = read_secret(row, secret=secret)
        if isinstance(plain, Refused):
            refuse(plain.reason)
        if incoming and not check_mask(incoming, plain, generic=True):
            refuse(Reason.MASK)
    elif incoming:
        refuse(Reason.MASK)
    return raw


@dataclass(repr=False)
class WritePlan:
    provider: str
    assistant: str
    identity_fields: dict
    row_values: dict = field(repr=False)
    reuse: ProviderCredentials | None = field(repr=False)
    stamp: bool = False
    clear_fallback: bool = False
    successor: AgentVersion | None = None
    # Set when re-entry is off and an unstamped stored key is kept as it was
    # before bindings: the row whose values were carried, if any.
    legacy_compat: bool = False
    legacy_base: ProviderCredentials | None = field(default=None, repr=False)
    retell_copy_base: int | None = None
    # The credential row ``apply`` wrote, if any.
    written_row: ProviderCredentials | None = field(default=None, repr=False)
    # The save switches the agent away from a voice provider: once written, every
    # key the agent stores is cleared but one typed in the save.
    leaving_voice: bool = False

    def apply(self, version):
        if self.successor is not None:
            # Snapshot the definition after the other fields in this edit were saved.
            version = self.successor
            version.description = version.agent_definition.description or ""
            version.save(force_insert=True)
            # A destination edit that forks a version is use of the agent, and
            # it may not have saved the agent row itself (a LiveKit destination
            # or a credential-only edit): the Agents list orders by this. A
            # queryset update, so no stale copy of the row is written back.
            AgentDefinition.no_workspace_objects.using("default").filter(
                pk=version.agent_definition_id
            ).update(updated_at=timezone.now())
        if (
            not self.row_values
            and not self.identity_fields
            and self.retell_copy_base is None
        ):
            return version
        snapshot = dict(version.configuration_snapshot or {})
        if self.retell_copy_base is not None:
            snapshot[RETELL_COPY_BASE] = self.retell_copy_base
        snapshot.update(self.identity_fields)
        if self.row_values:
            row = self.reuse or ProviderCredentials()
            if self.reuse and not self.reuse.agent_version_id:
                row.agent_definition = None
            row.agent_version = version
            for key, value in self.row_values.items():
                setattr(row, key, value)
            row.save()
            self.written_row = row
            version.credentials = row
            if self.stamp:
                target = row.agent_name or self.assistant
                snapshot[MARKER] = marker(
                    version, row, self.provider, target, row.server_url
                )
            else:
                snapshot.pop(MARKER, None)
        version.configuration_snapshot = snapshot
        version.save(update_fields=["configuration_snapshot", "updated_at"])
        return version


def _is_source(agent):
    from tracer.services.observability_switch import agent_is_source

    return agent_is_source(agent)


def _unbound_plan(
    plan,
    source,
    data,
    authored,
    *,
    key,
    label,
    copy,
    moved=False,
    leaving_voice=False,
):
    """Today's write for a provider with no voice binding: an unstamped row, which
    no voice reader accepts, so it never authorizes a voice destination.

    A switch away from a voice provider never carries that provider's stored key,
    on the row or on the definition: only a key typed in the same save is kept.
    """
    if not (data.provider_was_provided or authored):
        return plan
    row = source.row
    owned = row and source.version and row.agent_version_id == source.version.pk
    same_owner = (
        owned
        and not moved
        and not leaving_voice
        and (not copy or (key and is_masked(key)))
    )
    base = row if same_owner else None
    if base is not None and base.provider_type != "vapi":
        base = None  # A provider change starts from an empty row, as before.
    if _fresh(key):
        raw_key = key
    elif key and not is_masked(key):
        refuse(Reason.UNREADABLE)
    elif leaving_voice:
        raw_key = ""
    else:
        raw_key = base.api_key if base else ""
    typed = _value(data.assistant_id)
    plan.row_values = {
        "provider_type": "vapi",
        "api_key": raw_key,
        "api_secret": "",
        "assistant_id": typed or (base.assistant_id if base else ""),
        "agent_name": "",
        "server_url": "",
        "config_json": {},
        "max_concurrency": data.livekit_max_concurrency
        or (base.max_concurrency if base else None)
        or settings.DEFAULT_LIVEKIT_MAX_CONCURRENCY,
    }
    plan.reuse = row if owned and not copy else None
    plan.stamp = False
    plan.clear_fallback = bool((moved and source.agent.api_key) or leaving_voice)
    if leaving_voice:
        plan.leaving_voice = True
    if data.provider_was_provided or "assistant_id" in authored:
        kept = source.assistant if logical(label) == source.provider else ""
        plan.assistant = typed if "assistant_id" in authored else kept
        plan.identity_fields.update(provider=label, assistant_id=plan.assistant)
    return plan


_ROW_FIELDS = (
    "provider_type",
    "api_key",
    "api_secret",
    "assistant_id",
    "agent_name",
    "server_url",
    "config_json",
    "max_concurrency",
)


def _copy_unstamped(plan, row, label):
    """Today's harness copy of a version's own unstamped row: the same stored
    values on a new row of the child, never stamped as a binding."""
    plan.row_values = {name: getattr(row, name) for name in _ROW_FIELDS}
    plan.row_values["config_json"] = deepcopy(row.config_json)
    plan.provider = logical(label) or plan.provider
    plan.legacy_compat = True
    plan.legacy_base = row
    return plan


def plan_write(
    source: Source,
    data: ProviderCredentialsInput,
    *,
    copying=False,
    keep_unstamped=False,
    endpoint_moved=False,
):
    """Never turn a mask, a mutable label or an omitted field into provenance.

    ``keep_unstamped`` is for harness version copies, which carried the parent's
    own stored key before bindings; with re-entry off they still do.
    ``endpoint_moved`` marks a save whose endpoint move was approved (a key typed,
    or none): a provider outside voice storage then takes its typed key, since
    every other stored key is cleared once the save is written.
    """
    row = source.row
    authored = data.model_fields_set - {"provider", "provider_was_provided"}
    identity = source.provenance(repair=not copying)
    proven = isinstance(identity, tuple)
    old_provider = identity[0] if proven else source.provider
    if not source.version and not proven:
        old_provider = logical(source.agent.provider)
    requested = logical(data.provider)
    provider = (
        requested
        if data.provider_was_provided or authored or not source.version
        else old_provider
    )
    if not data.provider_was_provided and source.version and copying:
        provider = old_provider
    # Call preparation reads the authored label (notably livekit_bridge).
    # Normalize for binding comparisons and row storage, not for that snapshot.
    provider_label = data.provider
    if not data.provider_was_provided:
        provider_label = next(
            (
                label
                for label in (source.snapshot.get("provider"), source.agent.provider)
                if label and logical(label) == provider
            ),
            provider,
        )
    plan = WritePlan(provider, source.assistant, {}, {}, None)
    owner_error = source.owner_error()
    if owner_error in {Reason.OWNER, Reason.SOURCE}:
        refuse(owner_error)
    # An unrelated save or version copy carries no credential authorship. Keep
    # ambiguous history untouched rather than making settings-only changes fail.
    # A harness copy is always planned in full (it refuses an unproven parent once
    # re-entry is enforced); until then it keeps the parent's own unstamped row.
    if not authored and not data.provider_was_provided and keep_unstamped:
        if (
            copying
            and not proven
            and not reentry_enforced()
            and row is not None
            and source.version is not None
            and row.agent_version_id == source.version.pk
            and (row.api_key or row.api_secret)
        ):
            return _copy_unstamped(plan, row, data.provider)
    elif not authored and not data.provider_was_provided:
        vapi_carry_secret = bool(
            copying
            and provider == "vapi"
            and row
            and row.provider_type == "vapi"
            and row.api_secret
        )
        if not vapi_carry_secret and not (
            row
            and proven
            and (copying or not row.agent_version_id)
            and (row.api_key or row.api_secret)
        ):
            if copying and provider == "retell":
                # No row will be written. Keep the selected copy base, not the
                # highest-numbered sibling that activation happens to archive.
                plan.retell_copy_base = (
                    source.version.version_number if source.version else 0
                )
            return plan
    lk = provider == "livekit"
    key = _value(data.livekit_api_key if lk else data.api_key)
    secret = _value(data.livekit_api_secret) if lk else ""
    has_secrets = bool(
        (row and (row.api_key or row.api_secret)) or source.agent.api_key
    )
    fresh = _fresh(key) and (not lk or _fresh(secret))
    assistant = (
        _value(data.assistant_id) if "assistant_id" in authored else source.assistant
    )
    agent_name = _value(data.livekit_agent_name) if lk else ""
    new_target = agent_name or _value(data.assistant_id)
    explicit_pair = fresh and bool(new_target)
    moved_provider = provider != old_provider
    bound_move = moved_provider and proven and has_secrets
    # The destination a save of unstamped history keeps. A LiveKit row dispatches
    # by its own agent name, which may differ from a stale snapshot's. A Vapi,
    # Bland or Retell row keeps its destination in its own assistant ID.
    kept_targets = {source.assistant}
    if lk:
        kept_targets.add(_value(source.snapshot.get("livekit_agent_name")))
        if row is not None and row.provider_type == "livekit":
            kept_targets.add(row.agent_name or "")
    elif (
        row is not None
        and row.provider_type == STORAGE.get(provider)
        # A masked copy can keep a definition-linked row. An in-place edit
        # never takes one already owned by a different version.
        and (
            copying
            or row.agent_version_id is None
            or (source.version and row.agent_version_id == source.version.pk)
        )
    ):
        kept_targets.add(_value(row.assistant_id))
    kept_targets.discard("")
    # Either LiveKit name is the same destination. Any other stored key is kept
    # only for the one assistant its row and snapshot agree on; a sent blank is
    # a change too, so the key never outlives the assistant it was saved for.
    target_moved = bool(
        kept_targets
        and (
            bool(new_target) and new_target not in kept_targets
            if lk
            else "assistant_id" in authored and kept_targets != {new_target}
        )
    )
    if provider not in STORAGE:
        # Non-voice providers keep their compatibility fields on the definition;
        # they do not have a version-owned binding to authenticate. Leaving a
        # provider with stored secrets cannot carry those secrets to a new one.
        supplied_key = (
            key or _value(data.livekit_api_key) or _value(data.livekit_api_secret)
        )
        leaving_voice = (
            old_provider in STORAGE
            or logical(source.agent.provider) in STORAGE
            or bool(row and row.provider_type in {"retell", "livekit"})
        )
        leaving_keyed = leaving_voice and has_secrets
        enforced_leave = reentry_enforced() and leaving_voice and supplied_key
        switched_keyed = moved_provider and has_secrets and not _fresh(key)
        if bound_move or leaving_keyed or enforced_leave or switched_keyed:
            refuse(Reason.MOVED)
        # Until a key is typed, the save is today's: a resent mask keeps the
        # stored row, and nothing written here is read as a voice binding. A
        # voice provider's key is never carried to the new provider. A key typed
        # with an approved endpoint move is written too: it is the only key left.
        if endpoint_moved or not (reentry_enforced() and _fresh(supplied_key)):
            return _unbound_plan(
                plan,
                source,
                data,
                authored,
                key=key,
                label=provider_label,
                copy=copying,
                moved=moved_provider,
                leaving_voice=leaving_voice,
            )
        # The definition's own key may be re-submitted as is (creation writes it
        # before the version row is synced); a different key would replace a
        # stored one without a bound destination, so it must be entered afresh.
        if row or (has_secrets and supplied_key != _value(source.agent.api_key)):
            refuse(Reason.AMBIGUOUS)
        if data.provider_was_provided or "assistant_id" in authored:
            plan.assistant = (
                assistant if not moved_provider or "assistant_id" in authored else ""
            )
            plan.identity_fields.update(
                provider=provider_label, assistant_id=plan.assistant
            )
        return plan
    if (
        row
        and row.provider_type == "vapi"
        and not row.api_key
        and fresh
        and MARKER not in source.snapshot
        and not explicit_pair
    ):
        refuse(Reason.AMBIGUOUS)
    # Until re-entry is enforced, a same-destination edit or copy of unstamped
    # history keeps today's behaviour; it is written unstamped, never as a binding.
    # That includes an agent saved before versions, whose key is on the definition.
    legacy_compat = bool(
        not proven
        and has_secrets
        and not reentry_enforced()
        and not (explicit_pair and data.provider_was_provided)
        and not moved_provider
        and not target_moved
        # A row stored for another provider (say a LiveKit row under a Vapi
        # snapshot and definition) is not a same-destination save: rewriting it
        # would drop its secret and server.
        and not (row and row.provider_type != STORAGE[provider])
    )
    if not proven and has_secrets and not legacy_compat:
        # A definition-only key has no provider/version stamp. The only repair is
        # an expressly supplied destination and pair, not another copy of that key.
        if not explicit_pair or not data.provider_was_provided:
            refuse(Reason.AMBIGUOUS)
        if (
            moved_provider
            or (source.assistant and source.assistant != new_target)
            or (row and row.agent_version_id and (row.api_key or row.api_secret))
        ):
            plan.successor = _destination_change(
                source, copying=copying, fresh=explicit_pair
            )
    if proven and row:
        old_provider, old_target, old_server = identity
        if not moved_provider and "assistant_id" not in authored and not lk:
            assistant = old_target
        if moved_provider:
            assistant = _value(data.assistant_id)
        server = _value(data.livekit_url) if "livekit_url" in authored else old_server
        name = (
            _value(data.livekit_agent_name)
            if "livekit_agent_name" in authored
            else row.agent_name
        )
        target = name or assistant if lk else assistant
        if has_secrets and (
            moved_provider
            or (lk and server != old_server)
            or (target and target != old_target)
        ):
            server_moved = lk and not moved_provider and server != old_server
            plan.successor = _destination_change(
                source,
                copying=copying,
                fresh=explicit_pair and target == new_target,
                message=SERVER_URL_CHANGE_NEEDS_SECRETS if server_moved else None,
            )
        inherit = not moved_provider
    else:
        inherit = False
        name, server = _value(data.livekit_agent_name), _value(data.livekit_url)
    # A keyless provider switch must not carry a prior provider's target forward.
    if moved_provider and "assistant_id" not in authored:
        assistant = ""
    base = row if inherit else None
    if legacy_compat:
        # Today's behaviour: an edit keeps the version's own stored key, and a copy
        # takes it only when the request resends it masked (a harness copy always
        # took the parent's own key). It is never stamped.
        own_pk = source.version.pk if source.version is not None else None
        own = row if row and own_pk and row.agent_version_id == own_pk else None
        if (
            own is None
            and not copying
            and row is not None
            and not row.agent_version_id
            and row.agent_definition_id == source.agent.pk
        ):
            # An edit adopted the agent's row from before versions, as before.
            own = row
        masked = bool((key and is_masked(key)) or (secret and is_masked(secret)))
        base = own if (not copying or masked or keep_unstamped) else None
        if (
            base is None
            and copying
            and masked
            and row is not None
            and row.agent_definition_id == source.agent.pk
            and row.provider_type == STORAGE[provider]
            and not _recorded_owner(row)
        ):
            # As the masked copy read it before: the agent's legacy row. Never one
            # that 0076 left owned by another version a build recorded: that row
            # lends its key to the build made from it alone.
            base = row
        plan.legacy_compat = True
        plan.legacy_base = base
        # A mask means "keep what is stored", as it did before bindings.
        key = key if _fresh(key) else ""
        secret = secret if _fresh(secret) else ""
    if not inherit and lk:
        name, server = _value(data.livekit_agent_name), _value(data.livekit_url)
    if lk and server:
        try:
            parts = urlsplit(server)
        except ValueError:
            raise CredentialsNeedReentry(
                MESSAGES[Reason.AMBIGUOUS], Reason.AMBIGUOUS.value
            ) from None
        if (
            parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
        ):
            refuse(Reason.AMBIGUOUS)
    if legacy_compat and lk and base is not None:
        # As before bindings: a blank or omitted server, dispatch name or config
        # keeps the stored row's, and a different server needs the key and
        # secret typed again; it then saves as a new version.
        sent_server = server
        server = sent_server or base.server_url
        name = name or base.agent_name
        if (
            (base.api_key or base.api_secret)
            and sent_server
            and base.server_url
            and sent_server != base.server_url
        ):
            plan.successor = _destination_change(
                source,
                copying=copying,
                fresh=fresh,
                message=SERVER_URL_CHANGE_NEEDS_SECRETS,
            )
    raw_key = _secret(key, base)
    raw_secret = _secret(secret, base, secret=True) if lk else ""
    # Readers refuse a half pair; Save keeps it (as today) unless re-entry is enforced.
    if lk and bool(raw_key) != bool(raw_secret) and reentry_enforced():
        refuse(Reason.KEY)
    sent_config = "livekit_config_json" in authored and not (
        legacy_compat and data.livekit_config_json is None
    )
    config = (
        data.livekit_config_json if sent_config else (base.config_json if base else {})
    )
    vapi_base = None
    vapi_secret = ""
    vapi_config: dict = {}
    vapi_public_changed = False
    if provider == "vapi":
        vapi_base = (
            base
            if (
                base is not None
                and base.provider_type == "vapi"
                and not moved_provider
                and not target_moved
            )
            else None
        )
        if (
            vapi_base is None
            and not moved_provider
            and not target_moved
            and row is not None
            and row.provider_type == "vapi"
        ):
            own_pk = source.version.pk if source.version is not None else None
            if (own_pk and row.agent_version_id == own_pk) or (
                not copying
                and row.agent_version_id is None
                and row.agent_definition_id == source.agent.pk
            ):
                vapi_base = row
        existing_vapi_secret = vapi_base.api_secret if vapi_base is not None else ""
        existing_vapi_config = (
            deepcopy(vapi_base.config_json)
            if vapi_base is not None and isinstance(vapi_base.config_json, dict)
            else {}
        )
        vapi_incoming = (data.vapi_public_key or "").strip()
        if data.remove_vapi_public_key:
            vapi_secret = ""
            vapi_config = deepcopy(existing_vapi_config)
            vapi_config.pop("public_api_key", None)
            monitor_plan = vapi_config.get("monitorPlan")
            monitor_plan = dict(monitor_plan) if isinstance(monitor_plan, dict) else {}
            monitor_plan["controlAuthenticationEnabled"] = False
            vapi_config["monitorPlan"] = monitor_plan
            vapi_public_changed = True
        elif vapi_incoming and not is_masked(vapi_incoming):
            from simulate.services.agent_api_key_storage import require_persistent_key

            require_persistent_key()
            vapi_secret = vapi_incoming
            vapi_config = deepcopy(existing_vapi_config)
            vapi_config.pop("public_api_key", None)
            monitor_plan = vapi_config.get("monitorPlan")
            monitor_plan = dict(monitor_plan) if isinstance(monitor_plan, dict) else {}
            monitor_plan["controlAuthenticationEnabled"] = True
            vapi_config["monitorPlan"] = monitor_plan
            vapi_public_changed = True
        else:
            vapi_secret = existing_vapi_secret
            vapi_config = existing_vapi_config
    concurrency = (
        data.livekit_max_concurrency
        or (base.max_concurrency if base else None)
        or settings.DEFAULT_LIVEKIT_MAX_CONCURRENCY
    )
    if (
        base
        or raw_key
        or raw_secret
        or (provider == "vapi" and (bool(vapi_secret) or vapi_public_changed))
        or (lk and (name or server or config))
        or concurrency != settings.DEFAULT_LIVEKIT_MAX_CONCURRENCY
        # A platform LiveKit agent keeps its settings row even when every field is
        # blank; only a code agent saved blank from the agent page gets none.
        or (lk and data.provider_was_provided and not _is_source(source.agent))
    ):
        plan.row_values = {
            "provider_type": STORAGE[provider],
            "api_key": raw_key,
            "api_secret": raw_secret if lk else vapi_secret,
            "assistant_id": "" if lk else assistant,
            "agent_name": name if lk else "",
            "server_url": server if lk else "",
            "config_json": config if lk else vapi_config,
            "max_concurrency": concurrency,
        }
        if (
            not copying
            and plan.successor is None
            and row
            and (
                (source.version and row.agent_version_id == source.version.pk)
                or (proven and not row.agent_version_id)
                or (legacy_compat and base is row)
                or (provider == "vapi" and vapi_base is row)
            )
        ):
            plan.reuse = row
        plan.stamp = bool(raw_key and (fresh or proven)) or (
            proven and MARKER in source.snapshot
        )
    elif copying and provider == "retell" and not moved_provider:
        # No row will be written (e.g. a copy that resends provider without
        # credentials). Keep the selected copy base so Retell import follows
        # the copied version rather than guessing across archived siblings.
        plan.retell_copy_base = source.version.version_number if source.version else 0
    plan.assistant = assistant
    plan.identity_fields = {"provider": provider_label, "assistant_id": assistant}
    if legacy_compat:
        plan.stamp = False
        if plan.row_values and base is not None and not lk:
            if "assistant_id" not in authored:
                plan.row_values["assistant_id"] = base.assistant_id
        if (
            not data.provider_was_provided
            and "assistant_id" not in authored
            and plan.successor is None
        ):
            # As before bindings: a save that sends neither leaves both alone.
            plan.identity_fields = {}
            return plan
    if lk or moved_provider:
        plan.identity_fields.update(
            livekit_url=server if lk else "",
            livekit_agent_name=name if lk else "",
            livekit_config_json=config if lk else None,
        )
    plan.identity_fields["livekit_max_concurrency"] = concurrency
    plan.clear_fallback = bool(
        source.agent.api_key
        and not legacy_compat
        and (
            lk
            or moved_provider
            or assistant != (source.agent.assistant_id or "")
            or logical(source.agent.provider) != provider
        )
    )
    return plan


def lock_request_agent(request, agent_id, *, editing=False):
    organization = getattr(request, "organization", None) or request.user.organization
    workspace = getattr(request, "workspace", None) or getattr(
        request.user, "workspace", None
    )
    if editing:
        definitions = definitions_for_edit(
            organization_id=organization.pk, workspace=workspace
        )
    else:
        definitions = (
            AgentDefinition.no_workspace_objects.using("default")
            .filter(organization_id=organization.pk)
            .filter(workspace_scope_q(workspace, organization.pk))
            .select_for_update(of=("self",))
        )
    agent = definitions.get(pk=agent_id)
    if not scope_matches(agent, organization.pk, workspace):
        raise AgentDefinition.DoesNotExist
    return agent, workspace


def merge_definition_identity(agent, values, plan):
    """Update compatibility columns, never treat them as provenance."""
    if is_masked(values.get("api_key") or ""):
        values.pop("api_key")
    if (plan.clear_fallback and not values.get("api_key")) or (
        plan.provider == "livekit" and ("api_key" in values or agent.api_key)
    ):
        values["api_key"] = ""
    if plan.identity_fields:
        if (agent.provider or "") != plan.identity_fields["provider"]:
            values["provider"] = plan.identity_fields["provider"]
        if (agent.assistant_id or "") != plan.assistant:
            values["assistant_id"] = plan.assistant


def provider_change_clears(before, after) -> bool:
    """Whether a provider change makes the agent's stored keys reach another
    reader: the logical provider changes and either side is not a voice provider.

    A key saved for one provider never goes to another. A change between voice
    providers keeps the binding rules above (a pinned run keeps its version's
    key); any change to or from a non-voice provider, whatever its label, clears
    every stored key but one typed in the same save."""
    old, new = logical(before), logical(after)
    return old != new and not (old in STORAGE and new in STORAGE)


def _keyed_in_place(agent, version, values, url_before) -> bool:
    """Whether a key typed in a save that makes a new version also replaces the one
    ``version`` holds, for the run tests tied to it: only while ``version`` is
    reached at the endpoint the key was typed for."""
    if version is None or not fresh_endpoint_key(values):
        return False
    url = (version.configuration_snapshot or {}).get("websocket_url")
    return same_endpoint(url or url_before, agent.websocket_url)


def _write_concurrency(version, row, concurrency):
    """Save the sessions limit alone on ``version``'s own row, or on the agent's
    legacy one it reads."""
    rows = ProviderCredentials._base_manager.using("default")
    if row is not None and row.agent_version_id in (None, version.pk):
        rows.filter(pk=row.pk).update(
            max_concurrency=concurrency, updated_at=timezone.now()
        )
    else:
        rows.create(
            agent_version=version, provider_type="vapi", max_concurrency=concurrency
        )


def keys_typed_in(values):
    """The keys typed in this save: the API key, or a LiveKit API key."""
    typed = {fresh_endpoint_key(values)}
    typed.add(fresh_endpoint_key({"api_key": values.get("livekit_api_key")}))
    typed.discard("")
    return typed


@contextmanager
def edit_binding(
    agent,
    values,
    submitted,
    *,
    workspace,
    selection=CURRENT,
    defer_version_write=None,
):
    """Validate before the definition save; publish from its edited fields afterward."""
    from simulate.services.harness_agent_versions import environment_owned
    from simulate.services.hosted_harness import HostedHarnessError

    # An edit can rewrite the current version's provider row in place, which would
    # change the environment's checked version without a new one.
    if environment_owned(agent.pk):
        raise HostedHarnessError(
            "managed_by_environment",
            "An environment manages this agent; change it from there",
            status_code=409,
        )
    source = writer_source(agent, selection, workspace=workspace, lock_siblings=True)
    if selection is not CURRENT and source.version != locked_version(agent):
        refuse(Reason.MOVED)
    # Both edit surfaces pass through here, so a stored key never follows the
    # endpoint URL to a new destination without being typed again. Only an agent
    # that is not a voice provider after this save sends its key to the endpoint
    # URL: a voice provider's key goes to its provider's API, or to a LiveKit
    # row's own server URL, so its endpoint URL can change freely.
    provider_before = agent.provider
    url_before = agent.websocket_url
    provider_after = values["provider"] if "provider" in values else agent.provider
    endpoint_keyed = logical(provider_after) not in STORAGE
    moved = endpoint_keyed and refuse_moved_endpoint_key(
        agent, values, provider_after=provider_after
    )
    typed_keys = keys_typed_in(values)
    identity = source.provenance(repair=True)
    fallback = identity[0] if isinstance(identity, tuple) else source.provider
    if not source.version:
        fallback = agent.provider or ""
    data = ProviderCredentialsInput.from_request(values, submitted, fallback)
    plan = plan_write(source, data, endpoint_moved=moved)
    merge_definition_identity(agent, values, plan)
    saved_at = agent.updated_at
    yield
    defer = bool(
        defer_version_write() if callable(defer_version_write) else defer_version_write
    )
    version = source.version
    if version is None and plan.row_values and not defer:
        version = agent.create_version(
            description=agent.description,
            commit_message="Initial version",
            status="active",
            organization_id=agent.organization_id,
            workspace=workspace,
        )
    if version is not None and (
        plan.successor is not None
        or not defer
        or _keyed_in_place(agent, version, values, url_before)
    ):
        plan.apply(version)
        if plan.successor is None and not defer:
            snapshot = dict(version.configuration_snapshot or {})
            changed_snapshot = False
            synced = ["provider", "agent_type"]
            if agent.websocket_url != url_before or not pinned_endpoint(version):
                synced.append("websocket_url")
            for snap_key in synced:
                if snap_key in values:
                    new_val = getattr(agent, snap_key, "")
                    if snapshot.get(snap_key) != new_val:
                        snapshot[snap_key] = new_val
                        changed_snapshot = True
            if changed_snapshot:
                version.configuration_snapshot = snapshot
                version.save(update_fields=["configuration_snapshot", "updated_at"])
    elif version is not None and data.livekit_max_concurrency:
        _write_concurrency(version, source.row, data.livekit_max_concurrency)
    # An in-place edit of the version's provider row (LiveKit settings, the
    # Vapi public key) changes no column of the definition, so the caller never
    # saved it; the agents list orders by when it was last used.
    if (
        (not defer or data.livekit_max_concurrency)
        and plan.successor is None
        and plan.row_values
        and agent.updated_at == saved_at
    ):
        agent.updated_at = timezone.now()
        AgentDefinition.no_workspace_objects.using("default").filter(
            pk=agent.pk
        ).update(updated_at=agent.updated_at)
    # Read after the save: the provider the agent now has, against the one before.
    changed = provider_change_clears(provider_before, agent.provider)
    if moved or plan.leaving_voice or changed:
        clear_superseded_keys(
            agent,
            plan,
            values,
            typed_keys,
            providers=(provider_before, agent.provider),
            live_version=(
                version if defer and not (plan.leaving_voice or changed) else None
            ),
        )


def clear_superseded_keys(
    agent, plan, values, typed_keys, *, providers, live_version=None
):
    """Once a save that moves the endpoint, changes the provider to or from a
    non-voice one, or leaves a voice provider is written, clear every key the
    agent stores, in the same transaction, on every version (drafts included),
    its legacy row and the definition. Only a key typed in this save
    (``typed_keys``) stays, on the row and the definition that took it, and the key
    of an active ``live_version`` pinned to its own endpoint. The run reads the
    newest version, which an edit of the active one may not be.
    ``providers`` are the provider before the save and the one after.
    """
    written_key = plan.row_values.get("api_key")
    kept_row = plan.written_row if written_key and written_key in typed_keys else None
    definition_key = str(values.get("api_key") or "").strip()
    clear_moved_endpoint_keys(
        agent,
        providers=providers,
        keep_row_id=kept_row.pk if kept_row is not None else None,
        keep_definition_key=bool(definition_key) and definition_key in typed_keys,
        live_version=live_version,
    )


@primary_required
@transaction.atomic
def sync_locked(version, data):
    workspace = version.workspace or version.agent_definition.workspace
    agent = definitions_for_edit(
        organization_id=version.organization_id, workspace=workspace
    ).get(pk=version.agent_definition_id)
    source = writer_source(agent, version.pk, workspace=workspace, lock_siblings=True)
    plan = plan_write(source, data)
    if plan.successor is not None:
        values = {"api_key": data.api_key or ""}
        merge_definition_identity(agent, values, plan)
        for key, value in values.items():
            setattr(agent, key, value)
        agent.save(update_fields=[*values, "updated_at"])
    elif plan.clear_fallback:
        agent.api_key = ""
        agent.save(update_fields=["api_key", "updated_at"])
    written = plan.apply(source.version)
    version.refresh_from_db(using="default")
    return written
