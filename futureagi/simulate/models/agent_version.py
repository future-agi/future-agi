import uuid

from django.conf import settings
from django.db import models, transaction
from django.db.models.expressions import CombinedExpression
from django.utils import timezone

from accounts.models import Organization
from simulate.pydantic_schemas.agent_version import AgentConfigurationSnapshot
from tfc.utils.base_model import BaseModel

_UNSET_WORKSPACE = object()


def merged_snapshot(**fields):
    """Patch only the named facts on the live PostgreSQL snapshot, not a stale copy."""
    return CombinedExpression(
        models.F("configuration_snapshot"),
        "||",
        models.Value(fields, output_field=models.JSONField()),
        output_field=models.JSONField(),
    )


class AgentVersionRestoreError(ValueError):
    """Expected restore refusal with a fixed, client-safe validation message."""


class AgentVersion(BaseModel):
    """
    Model to store different versions of agent definitions
    """

    class StatusChoices(models.TextChoices):
        DRAFT = "draft", "Draft"
        ACTIVE = "active", "Active"
        ARCHIVED = "archived", "Archived"
        DEPRECATED = "deprecated", "Deprecated"

    class RuleChangeKind(models.TextChoices):
        FIX = "fix", "Fix"
        POLICY = "policy", "Policy change"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    # Version information
    version_number = models.PositiveIntegerField(
        help_text="Version number of the agent"
    )

    version_name = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        help_text="Human-readable version name (e.g., 'v1.2.3')",
    )

    status = models.CharField(
        max_length=20,
        choices=StatusChoices.choices,
        default=StatusChoices.DRAFT,
        help_text="Current status of this version",
    )

    activated_at = models.DateTimeField(
        blank=True,
        null=True,
        help_text="Timestamp when this version was first activated",
    )

    # Performance metrics
    score = models.DecimalField(
        max_digits=3,
        decimal_places=1,
        blank=True,
        null=True,
        help_text="Performance score (0.0 to 10.0)",
    )

    test_count = models.PositiveIntegerField(
        default=0, help_text="Number of tests run for this version"
    )

    pass_rate = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        blank=True,
        null=True,
        help_text="Test pass rate percentage",
    )

    # Version details
    description = models.TextField(help_text="Description of changes in this version")

    commit_message = models.TextField(
        help_text="Commit message for the agent version",
        null=True,
        blank=True,
    )

    release_notes = models.TextField(
        blank=True, null=True, help_text="Detailed release notes for this version"
    )

    # Relationships
    agent_definition = models.ForeignKey(
        "simulate.AgentDefinition",
        on_delete=models.CASCADE,
        related_name="versions",
        help_text="Parent agent definition",
    )

    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="agent_versions",
        help_text="Organization this version belongs to",
    )
    workspace = models.ForeignKey(
        "accounts.Workspace",
        on_delete=models.CASCADE,
        related_name="agent_versions",
        null=True,
        blank=True,
    )

    # Configuration snapshot (JSON field to store the exact configuration at this version)
    configuration_snapshot = models.JSONField(
        default=dict, help_text="Snapshot of agent configuration at this version"
    )
    # Whether the prompt rules this version changed fix the agent or change its policy; set only by a nudge answer.
    rule_change_kind = models.CharField(
        max_length=8, choices=RuleChangeKind.choices, null=True, blank=True
    )

    class Meta:
        db_table = "simulate_agent_version"
        verbose_name = "Agent Version"
        verbose_name_plural = "Agent Versions"
        ordering = ["-version_number"]
        unique_together = ["agent_definition", "version_number"]

    def __str__(self):
        return f"{self.agent_definition.agent_name} - v{self.version_number}"

    def save(self, *args, **kwargs):
        # Auto-generate version number if not provided
        if not self.version_number:
            latest_version = (
                AgentVersion.objects.filter(agent_definition=self.agent_definition)
                .order_by("-version_number")
                .first()
            )

            if latest_version:
                self.version_number = latest_version.version_number + 1
            else:
                self.version_number = 1

        # Auto-generate version name if not provided
        if not self.version_name:
            self.version_name = f"v{self.version_number}"

        # Create a snapshot of the current configuration
        if not self.configuration_snapshot:
            self.configuration_snapshot = self.create_snapshot(
                commit_message=self.commit_message
            )

        update_fields = kwargs.get("update_fields")
        # Record when a version first enters active status without mutating
        # unrelated partial saves or deferred instances.
        if (
            self.status == self.StatusChoices.ACTIVE
            and (
                self._state.adding or update_fields is None or "status" in update_fields
            )
            and "activated_at" not in self.get_deferred_fields()
            and self.activated_at is None
        ):
            self.activated_at = timezone.now()
            if update_fields is not None:
                fields = list(update_fields)
                if "activated_at" not in fields:
                    fields.append("activated_at")
                    kwargs["update_fields"] = fields

        super().save(*args, **kwargs)

    @property
    def is_active(self):
        """Check if this version is currently active"""
        return self.status == self.StatusChoices.ACTIVE

    @property
    def is_latest(self):
        """Check if this is the latest version"""
        latest = (
            AgentVersion.objects.filter(agent_definition=self.agent_definition)
            .order_by("-version_number")
            .first()
        )
        return self == latest if latest else False

    def _scope_workspace(self, workspace):
        # Omitted means the agent's own workspace, as for the request that owns it.
        if workspace is _UNSET_WORKSPACE:
            return self.agent_definition.workspace
        return workspace

    @transaction.atomic
    def activate(self, *, organization_id=None, workspace=_UNSET_WORKSPACE):
        """Only switch statuses; never write back the caller's stale snapshot."""
        from simulate.models.agent_definition import AgentDefinition
        from simulate.services.voice_binding import (
            lock_source,
            scope_matches,
            workspace_scope_q,
        )

        organization_id = organization_id or self.organization_id
        requested_workspace = self._scope_workspace(workspace)
        # Re-fetch without the request's workspace filter, scoped by the explicit
        # organization and workspace instead.
        agent = (
            AgentDefinition.no_workspace_objects.using("default")
            .select_for_update(of=("self",))
            .filter(pk=self.agent_definition_id, organization_id=organization_id)
            .filter(workspace_scope_q(requested_workspace, organization_id))
            .first()
        )
        if agent is None:
            raise AgentVersion.DoesNotExist
        # Every sibling of the authorized agent is archived, as before.
        versions = AgentVersion.no_workspace_objects.using("default").filter(
            agent_definition=agent
        )
        siblings = list(versions.select_for_update(of=("self",)).order_by("pk"))
        selected = next((item for item in siblings if item.pk == self.pk), None)
        if selected is None or not scope_matches(
            selected, organization_id, requested_workspace
        ):
            raise AgentVersion.DoesNotExist
        lock_source(agent, selected)
        versions.exclude(pk=selected.pk).update(status=self.StatusChoices.ARCHIVED)
        # Save status and activation time so the post_save activation receiver
        # still runs (it gives back harness drafts this activation archived).
        self.status = self.StatusChoices.ACTIVE
        self.activated_at = selected.activated_at or timezone.now()
        self.save(update_fields=["status", "activated_at", "updated_at"])

    def create_snapshot(self, commit_message):
        """Create a snapshot of the current agent configuration"""
        agent = self.agent_definition

        knowledge_base_value = (
            str(agent.knowledge_base_id) if agent.knowledge_base_id else None
        )

        # Read non-secret LiveKit fields from version's own ProviderCredentials.
        livekit_url = ""
        livekit_agent_name = ""
        livekit_config_json = None
        livekit_max_concurrency = settings.DEFAULT_LIVEKIT_MAX_CONCURRENCY
        try:
            creds = self.credentials
            if creds:
                # Concurrency applies to every provider (livekit / vapi /
                # retell), so the snapshot mirrors the live credential column
                # regardless of provider — the runner reads it generically.
                livekit_max_concurrency = (
                    creds.max_concurrency or settings.DEFAULT_LIVEKIT_MAX_CONCURRENCY
                )
                if creds.provider_type == "livekit":
                    livekit_url = creds.server_url or ""
                    livekit_agent_name = creds.agent_name or ""
                    livekit_config_json = creds.config_json
        except AgentVersion.credentials.RelatedObjectDoesNotExist:
            pass

        # Imported here: the switch imports the simulate models.
        from tracer.services.observability_switch import observability_is_on

        schema = AgentConfigurationSnapshot(
            inbound=agent.inbound,
            target_speaks_first=agent.target_speaks_first,
            language=agent.language,
            languages=agent.languages or [],
            provider=agent.provider,
            agent_name=agent.agent_name,
            agent_type=agent.agent_type,
            description=agent.description,
            assistant_id=agent.assistant_id,
            authentication_method=agent.authentication_method or "",
            commit_message=commit_message,
            contact_number=agent.contact_number,
            knowledge_base=knowledge_base_value,
            observability_enabled=observability_is_on(agent),
            model=agent.model,
            model_details=agent.model_details,
            websocket_url=agent.websocket_url,
            livekit_url=livekit_url,
            livekit_agent_name=livekit_agent_name,
            livekit_config_json=livekit_config_json or None,
            livekit_max_concurrency=livekit_max_concurrency,
        )

        snake = schema.model_dump(exclude_none=True)
        from simulate.services.voice_binding import MARKER, RETELL_COPY_BASE

        existing = self.configuration_snapshot or {}
        if RETELL_COPY_BASE in existing:
            snake[RETELL_COPY_BASE] = existing[RETELL_COPY_BASE]
        if MARKER in existing:
            # The definition is mutable. Preserve this version's authored identity.
            for key in (
                MARKER,
                "provider",
                "assistant_id",
                "livekit_agent_name",
                "livekit_url",
            ):
                if key in existing:
                    snake[key] = existing[key]
        return snake

    @transaction.atomic
    def restore_from_snapshot(
        self, *, organization_id=None, workspace=_UNSET_WORKSPACE
    ):
        """Restore configuration, never historical secrets, ownership or status."""
        from simulate.models.agent_definition import AgentDefinition
        from simulate.services.voice_binding import (
            lock_source,
            logical,
            workspace_scope_q,
        )

        organization_id = organization_id or self.organization_id
        requested_workspace = self._scope_workspace(workspace)
        agent = (
            AgentDefinition.no_workspace_objects.using("default")
            .select_for_update(of=("self",))
            .filter(pk=self.agent_definition_id, organization_id=organization_id)
            .filter(workspace_scope_q(requested_workspace, organization_id))
            .first()
        )
        if agent is None:
            raise AgentVersion.DoesNotExist
        version = (
            AgentVersion.no_workspace_objects.using("default")
            .select_for_update(of=("self",))
            .filter(pk=self.pk, agent_definition=agent, organization_id=organization_id)
            .filter(workspace_scope_q(requested_workspace, organization_id))
            .first()
        )
        if version is None:
            raise AgentVersion.DoesNotExist
        lock_source(agent, version)
        snapshot = version.configuration_snapshot
        if not snapshot:
            raise AgentVersionRestoreError("No configuration snapshot available")
        # Import readers still use the definition key. Keep the current key for
        # the same destination; never move it or copy a key from history.
        provider = snapshot.get("provider")
        assistant = snapshot.get("assistant_id")
        previous_provider = agent.provider
        current = (logical(agent.provider), agent.assistant_id or "")
        if current != (logical(provider), assistant or ""):
            agent.api_key = ""
        agent.assistant_id = assistant
        agent.provider = provider
        fields = {
            "agent_name",
            "agent_type",
            "contact_number",
            "inbound",
            "target_speaks_first",
            "description",
            "assistant_id",
            "provider",
            "language",
            "languages",
            "model",
            "model_details",
            "authentication_method",
        }
        for name in fields.intersection(snapshot):
            setattr(agent, name, snapshot[name])
        if "knowledge_base" in snapshot:
            from simulate.services.agent_definition import knowledge_base_in_scope

            kb_id = snapshot["knowledge_base"]
            if kb_id is not None and knowledge_base_in_scope(kb_id, agent=agent):
                agent.knowledge_base_id = (
                    kb_id if isinstance(kb_id, uuid.UUID) else uuid.UUID(str(kb_id))
                )
            else:
                agent.knowledge_base_id = None
        from simulate.models.agent_skill import AgentVersionSkill
        from simulate.models.harness_versioning import HarnessAgentVersionRuntime
        from simulate.services.agent_skills import (
            copy_version_skills,
            supports_library_skills,
            version_bindings_map,
        )

        version_runtime = (
            HarnessAgentVersionRuntime.no_workspace_objects.filter(
                agent_version_id=version.id
            )
            .defer("credential_blob", "diff")
            .first()
        )
        has_skills_history = AgentVersionSkill.objects.filter(
            agent_version__agent_definition_id=agent.id
        ).exists()
        if supports_library_skills(agent, version_runtime):
            from simulate.services.harness_agent_versions import create_agent_version

            has_active = AgentVersion.no_workspace_objects.filter(
                agent_definition=agent,
                status=AgentVersion.StatusChoices.ACTIVE,
                deleted=False,
            ).exists()
            if (
                has_active
                and version_runtime is not None
                and version_runtime.preflight_status
                not in (
                    HarnessAgentVersionRuntime.PreflightStatus.PASSED,
                    HarnessAgentVersionRuntime.PreflightStatus.LEGACY,
                )
            ):
                raise AgentVersionRestoreError(
                    "Only a checked version can be restored while a production version is active."
                )
            agent.save()
            restored_version = create_agent_version(
                agent,
                parent=version,
                env=None,
                trigger=HarnessAgentVersionRuntime.Trigger.SKILLS,
                activate=True,
                library_skills=version_bindings_map(version, exclude_deleted=True),
                commit_message_override=f"Rolled back to v{version.version_number}",
                force_new=True,
                copy_parent_preflight=True,
                raise_on_promotion_error=True,
            )
            self.configuration_snapshot = snapshot
            self.agent_definition = agent
            self._restored_version = restored_version
        else:
            agent.save()
            self.configuration_snapshot = snapshot
            self.agent_definition = agent
            if has_skills_history:
                restored_version = agent.create_version(
                    description=version.description,
                    commit_message=f"Rolled back to v{version.version_number}",
                    status=AgentVersion.StatusChoices.DRAFT,
                    organization_id=organization_id,
                    workspace=requested_workspace,
                )
                copy_version_skills(version, restored_version)
                self._restored_version = restored_version
        from simulate.services.voice_binding_writer import provider_change_clears

        if provider_change_clears(previous_provider, agent.provider):
            # A key saved for one provider never reaches another, and a voice
            # provider's endpoint URL could change freely. Cleared once the
            # restored version is written, so a key it copied goes too.
            from simulate.services.agent_definition import clear_moved_endpoint_keys

            clear_moved_endpoint_keys(
                agent,
                providers=(previous_provider, agent.provider),
                keep_definition_key=False,
            )
            if not getattr(self, "_restored_version", None):
                active = agent.active_version or agent.latest_version
                if active is not None:
                    active_snapshot = dict(active.configuration_snapshot or {})
                    active_snapshot["provider"] = agent.provider
                    active_snapshot["agent_type"] = agent.agent_type
                    active_snapshot["websocket_url"] = agent.websocket_url or ""
                    active.configuration_snapshot = active_snapshot
                    active.save(update_fields=["configuration_snapshot", "updated_at"])
        return agent
