"""Plan against a locked pre-edit tuple; publish its row and snapshot together."""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import urlsplit

from django.conf import settings
from django.db import transaction

from simulate.models import AgentDefinition
from simulate.models.agent_definition import ProviderCredentials
from simulate.services.agent_definition import CredentialsNeedReentry, is_masked
from simulate.services.types.agent_definition import ProviderCredentialsInput
from simulate.services.voice_binding import (
    CURRENT,
    MARKER,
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
)
from tfc.routers import primary_required


def refuse(reason):
    raise CredentialsNeedReentry(reason.value)


def writer_source(agent, selection=CURRENT, *, workspace=None, lock_siblings=False):
    """Select under the definition lock, never default an explicit bad selection."""
    if lock_siblings:
        # Activation and the edit switch also update sibling snapshots/statuses.
        list(
            agent.versions.only("pk").select_for_update(of=("self",)).order_by("pk")
        )
    version = locked_version(agent, selection)
    if version is None and selection is not CURRENT:
        refuse(Reason.SOURCE)
    if version and not scope_matches(version, agent.organization_id, workspace):
        refuse(Reason.OWNER)
    return lock_source(agent, version)


def _destination_change(*, copying, fresh):
    """A keyed destination move needs fresh credentials and a separate version.

    An in-place edit never forks implicitly or reinterprets an existing pin.
    Clearing an identity disables it and is not a move to another destination.
    """
    if not copying or not fresh:
        refuse(Reason.MOVED)


def _value(value):
    return (value or "").strip()


def _fresh(value):
    return bool(value) and not is_masked(value) and not value.startswith("enc::")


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

    def apply(self, version):
        if not self.row_values and not self.identity_fields:
            return
        snapshot = dict(version.configuration_snapshot or {})
        snapshot.update(self.identity_fields)
        if self.row_values:
            row = self.reuse or ProviderCredentials()
            if self.reuse and not self.reuse.agent_version_id:
                row.agent_definition = None
            row.agent_version = version
            for key, value in self.row_values.items():
                setattr(row, key, value)
            row.save()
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


def plan_write(source: Source, data: ProviderCredentialsInput, *, copying=False):
    """Never turn a mask, a mutable label or an omitted field into provenance."""
    row = source.row
    authored = data.model_fields_set - {"provider", "provider_was_provided"}
    identity = source.provenance(repair=not copying)
    proven = isinstance(identity, tuple)
    old_provider = identity[0] if proven else source.provider
    if not source.version and not proven:
        old_provider = logical(source.agent.provider)
    requested = logical(data.provider)
    provider = (
        requested if data.provider_was_provided or authored or not source.version else old_provider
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
    # An unrelated edit doesn't adopt, alter or stamp ambiguous history.
    if not copying and not authored and not data.provider_was_provided:
        if not (row and not row.agent_version_id and proven and row.api_key):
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
    new_target = _value(data.livekit_agent_name) or assistant if lk else assistant
    explicit_pair = bool(
        fresh
        and new_target
        and ("assistant_id" in authored or (lk and "livekit_agent_name" in authored))
    )
    moved_provider = provider != old_provider
    if provider not in STORAGE:
        if has_secrets and (moved_provider or key or secret or copying):
            refuse(Reason.MOVED)
        if key or secret:
            refuse(Reason.AMBIGUOUS)
        if data.provider_was_provided or "assistant_id" in authored:
            plan.assistant = (
                assistant if not moved_provider or "assistant_id" in authored else ""
            )
            plan.identity_fields.update(provider=provider_label, assistant_id=plan.assistant)
        return plan
    if (
        row and row.provider_type == "vapi" and not row.api_key
        and fresh and MARKER not in source.snapshot and not explicit_pair
    ):
        refuse(Reason.AMBIGUOUS)
    if not proven and has_secrets:
        # A definition-only key has no provider/version stamp. The only repair is
        # an expressly supplied destination and pair, not another copy of that key.
        if not explicit_pair or not data.provider_was_provided:
            refuse(Reason.AMBIGUOUS)
        if (
            moved_provider or (source.assistant and source.assistant != new_target)
            or (row and row.agent_version_id and (row.api_key or row.api_secret))
        ):
            _destination_change(copying=copying, fresh=fresh)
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
            _destination_change(copying=copying, fresh=explicit_pair)
        inherit = not moved_provider
    else:
        inherit = False
        name, server = _value(data.livekit_agent_name), _value(data.livekit_url)
    # A keyless provider switch must not carry a prior provider's target forward.
    if moved_provider and "assistant_id" not in authored:
        assistant = ""
    base = row if inherit else None
    if not inherit and lk:
        name, server = _value(data.livekit_agent_name), _value(data.livekit_url)
    if lk and server:
        try:
            parts = urlsplit(server)
        except ValueError:
            raise CredentialsNeedReentry(Reason.AMBIGUOUS.value) from None
        if (
            parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
        ):
            refuse(Reason.AMBIGUOUS)
    raw_key = _secret(key, base)
    raw_secret = _secret(secret, base, secret=True) if lk else ""
    if lk and bool(raw_key) != bool(raw_secret):
        refuse(Reason.KEY)
    config = (
        data.livekit_config_json
        if "livekit_config_json" in authored
        else (base.config_json if base else {})
    )
    concurrency = (
        data.livekit_max_concurrency
        or (base.max_concurrency if base else None)
        or settings.DEFAULT_LIVEKIT_MAX_CONCURRENCY
    )
    if (
        base
        or raw_key
        or raw_secret
        or (lk and (name or server or config))
        or concurrency != settings.DEFAULT_LIVEKIT_MAX_CONCURRENCY
    ):
        plan.row_values = {
            "provider_type": STORAGE[provider],
            "api_key": raw_key,
            "api_secret": raw_secret,
            "assistant_id": "" if lk else assistant,
            "agent_name": name if lk else "",
            "server_url": server if lk else "",
            "config_json": config if lk else {},
            "max_concurrency": concurrency,
        }
        if not copying and row and (
            (source.version and row.agent_version_id == source.version.pk)
            or (proven and not row.agent_version_id)
        ):
            plan.reuse = row
        plan.stamp = bool(raw_key and (fresh or proven)) or (
            proven and MARKER in source.snapshot
        )
    plan.assistant = assistant
    plan.identity_fields = {"provider": provider_label, "assistant_id": assistant}
    if lk or moved_provider:
        plan.identity_fields.update(
            livekit_url=server if lk else "",
            livekit_agent_name=name if lk else "",
            livekit_config_json=config if lk else None,
        )
    plan.identity_fields["livekit_max_concurrency"] = concurrency
    plan.clear_fallback = bool(
        source.agent.api_key
        and (
            lk
            or moved_provider
            or assistant != (source.agent.assistant_id or "")
            or logical(source.agent.provider) != provider
        )
    )
    return plan


def lock_request_agent(request, agent_id):
    organization = getattr(request, "organization", None) or request.user.organization
    workspace = getattr(request, "workspace", None) or getattr(
        request.user, "workspace", None
    )
    agent = AgentDefinition.objects.select_for_update(of=("self",)).get(
        pk=agent_id, organization=organization
    )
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


def edit_binding(agent, values, submitted, *, workspace, selection=CURRENT):
    source = writer_source(
        agent,
        selection,
        workspace=workspace,
        lock_siblings=selection is not CURRENT or "observability_enabled" in values,
    )
    if selection is not CURRENT and source.version != locked_version(agent):
        refuse(Reason.MOVED)
    identity = source.provenance(repair=True)
    fallback = identity[0] if isinstance(identity, tuple) else source.provider
    if not source.version:
        fallback = agent.provider or ""
    data = ProviderCredentialsInput.from_request(values, submitted, fallback)
    plan = plan_write(source, data)
    merge_definition_identity(agent, values, plan)
    version = source.version
    if version is None and plan.row_values:
        version = agent.create_version(
            description=agent.description,
            commit_message="Initial version",
            status="active",
        )
    if version is not None:
        plan.apply(version)


@primary_required
@transaction.atomic
def sync_locked(version, data):
    agent = AgentDefinition.objects.select_for_update(of=("self",)).get(
        pk=version.agent_definition_id
    )
    source = writer_source(agent, version.pk, workspace=agent.workspace)
    plan = plan_write(source, data)
    if plan.clear_fallback:
        agent.api_key = ""
        agent.save(update_fields=["api_key", "updated_at"])
    plan.apply(source.version)
    version.refresh_from_db(using="default")
