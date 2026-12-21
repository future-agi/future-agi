import uuid

from django.contrib.postgres.fields import ArrayField
from django.db import models, transaction
from django.utils import timezone

from accounts.models import Organization
from model_hub.models.develop_dataset import KnowledgeBaseFile
from simulate.models.fields import EncryptedTokenField
from tfc.utils.base_model import BaseModel
from tracer.models.observability_provider import ObservabilityProvider

_UNSET_WORKSPACE = object()


class AgentDefinitionAuthenticationChoices(models.TextChoices):
    API_KEY = "api_key", "Api Key"


class AgentTypeChoices(models.TextChoices):
    VOICE = "voice", "Voice"
    TEXT = "text", "Text"


class AgentDefinition(BaseModel):
    """
    Model to store AI agent definitions for simulation
    """

    class LanguageChoices(models.TextChoices):
        ARABIC = "ar", "Arabic"
        BULGARIAN = "bg", "Bulgarian"
        CHINESE_SIMPLIFIED = "zh", "Chinese Simplified"
        CZECH = "cs", "Czech"
        DANISH = "da", "Danish"
        DUTCH = "nl", "Dutch"
        ENGLISH = "en", "English"
        FINNISH = "fi", "Finnish"
        FRENCH = "fr", "French"
        GERMAN = "de", "German"
        GREEK = "el", "Greek"
        HINDI = "hi", "Hindi"
        HUNGARIAN = "hu", "Hungarian"
        INDONESIAN = "id", "Indonesian"
        ITALIAN = "it", "Italian"
        JAPANESE = "ja", "Japanese"
        KOREAN = "ko", "Korean"
        MALAY = "ms", "Malay"
        NORWEGIAN = "no", "Norwegian"
        POLISH = "pl", "Polish"
        PORTUGUESE = "pt", "Portuguese"
        ROMANIAN = "ro", "Romanian"
        RUSSIAN = "ru", "Russian"
        SLOVAK = "sk", "Slovak"
        SPANISH = "es", "Spanish"
        SWEDISH = "sv", "Swedish"
        TURKISH = "tr", "Turkish"
        UKRAINIAN = "uk", "Ukrainian"
        VIETNAMESE = "vi", "Vietnamese"

    # Alias for backwards compatibility (many call sites use AgentDefinition.AgentTypeChoices)
    AgentTypeChoices = AgentTypeChoices

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    agent_name = models.CharField(max_length=255, help_text="Name of the AI agent")

    agent_type = models.CharField(
        max_length=255,
        choices=AgentTypeChoices.choices,
        default=AgentTypeChoices.VOICE,
    )

    contact_number = models.CharField(
        max_length=50,
        help_text="Phone number associated with the AI agent",
        blank=True,
        null=True,
    )

    inbound = models.BooleanField(help_text="Whether the agent handles inbound calls")

    target_speaks_first = models.BooleanField(
        null=True,
        blank=True,
        help_text=(
            "Whether the target agent speaks first (greets) in a hosted voice "
            "simulation. True: the simulator waits for the target's greeting; "
            "False: the simulator opens the conversation; null: derive from "
            "inbound/outbound. Retell targets always let the simulator open "
            "(SDK limitation)."
        ),
    )

    description = models.TextField(
        help_text="Detailed description of the AI agent's purpose and capabilities"
    )

    assistant_id = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        help_text="External identifier for the assistant",
    )

    provider = models.CharField(
        max_length=255, blank=True, null=True, help_text="Provider of the AI agent"
    )

    language = models.CharField(
        max_length=2,
        choices=LanguageChoices.choices,
        help_text="Language of the agent",
        null=True,
        blank=True,
    )

    languages = ArrayField(
        models.CharField(
            max_length=2,
            choices=LanguageChoices.choices,
            help_text="Language of the agent",
        ),
        blank=True,
        null=True,
    )

    websocket_url = models.URLField(
        max_length=500,
        blank=True,
        null=True,
        help_text="WebSocket URL for real-time communication with the agent",
    )

    websocket_headers = models.JSONField(
        blank=True,
        null=True,
        default=dict,
        help_text="Headers to be sent to the websocket server",
    )

    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="agent_definitions",
        help_text="Organization this agent definition belongs to",
    )
    workspace = models.ForeignKey(
        "accounts.Workspace",
        on_delete=models.CASCADE,
        related_name="agent_definitions",
        null=True,
        blank=True,
    )

    knowledge_base = models.ForeignKey(
        KnowledgeBaseFile, on_delete=models.CASCADE, null=True, blank=True
    )

    # Stored as enc:: ciphertext; reads return plaintext and still accept the
    # plaintext rows written before encryption (encrypt_agent_api_keys converts
    # them). max_length only bounds request input; the column is text.
    api_key = EncryptedTokenField(
        max_length=255, null=True, blank=True, help_text="API key for the agent"
    )

    observability_provider = models.OneToOneField(
        ObservabilityProvider,
        on_delete=models.CASCADE,
        related_name="agent_definition",
        blank=True,
        null=True,
    )
    # The Observe project a code agent's production traces land in, chosen by
    # the user. Independent of observability_provider, which for a code agent
    # only gates the export of simulation spans to its hidden project.
    production_project = models.ForeignKey(
        "tracer.Project",
        on_delete=models.SET_NULL,
        related_name="production_agents",
        blank=True,
        null=True,
    )

    authentication_method = models.CharField(
        choices=AgentDefinitionAuthenticationChoices,
        default=AgentDefinitionAuthenticationChoices.API_KEY,
        blank=True,
        null=True,
    )

    model = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        help_text="Model of the agent",
    )

    model_details = models.JSONField(
        blank=True,
        null=True,
        help_text="Details of the model",
        default=dict,
    )

    # When someone confirmed what the first reading found of an agent connected
    # on its own; until then it is not built or run.
    found_checked_at = models.DateTimeField(null=True, blank=True)
    source_checked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "simulate_agent_definition"
        verbose_name = "Agent Definition"
        verbose_name_plural = "Agent Definitions"
        ordering = ["-created_at"]
        indexes = [
            # The Agents list: one organization's live agents, most recently
            # used first.
            models.Index(
                fields=["organization", "-updated_at", "-created_at", "-id"],
                condition=models.Q(deleted=False),
                name="idx_agent_def_org_updated",
            ),
        ]

    def __str__(self):
        return f"{self.agent_name} - {self.contact_number}"

    @property
    def active_version(self):
        """Get the currently active version of this agent (highest version number)."""
        return self.versions.filter(status="active").order_by("-version_number").first()

    @property
    def latest_version(self):
        """Get the latest version of this agent"""
        return self.versions.order_by("-version_number").first()

    @property
    def version_count(self):
        """Get the total number of versions for this agent"""
        return self.versions.count()

    def get_version(self, id):
        """Get the currently active version of this agent"""
        return self.versions.filter(id=id).first()

    @transaction.atomic
    def create_version(
        self,
        description,
        commit_message,
        release_notes=None,
        status="draft",
        version_number=None,
        *,
        organization_id=None,
        workspace=_UNSET_WORKSPACE,
    ):
        """Create a version of this definition, re-fetched under its lock.

        The request's workspace filter must not hide it (a job or another
        workspace may create the version). A caller that passes an organization
        or workspace gets the version only inside that scope; one that passes
        neither already holds this definition, as before.
        """
        from simulate.models.agent_version import AgentVersion
        from simulate.services.voice_binding import workspace_scope_q

        definitions = (
            AgentDefinition.no_workspace_objects.using("default")
            .select_for_update(of=("self",))
            .filter(pk=self.pk)
        )
        if organization_id is not None:
            definitions = definitions.filter(organization_id=organization_id)
        if workspace is not _UNSET_WORKSPACE:
            scope_org = organization_id or self.organization_id
            definitions = definitions.filter(workspace_scope_q(workspace, scope_org))
        definition = definitions.first()
        if definition is None:
            raise AgentDefinition.DoesNotExist
        # A new version is use of the agent, whichever column changed with it:
        # the Agents list orders by this. A queryset update, so no stale copy of
        # the row is written back while its lock is held.
        AgentDefinition.no_workspace_objects.using("default").filter(
            pk=definition.pk
        ).update(updated_at=timezone.now())
        if version_number is None:
            # Numbered over every row of the locked agent, in any workspace, so a
            # caller outside the agent's workspace cannot reuse a taken number.
            numbers = AgentVersion._base_manager.using("default").filter(
                agent_definition_id=definition.pk
            )
            top = numbers.aggregate(top=models.Max("version_number"))["top"]
            version_number = (top or 0) + 1
        version = AgentVersion.objects.create(
            agent_definition=definition,
            organization=definition.organization,
            commit_message=commit_message,
            description=description,
            release_notes=release_notes,
            status=status,
            workspace=definition.workspace,
            version_number=version_number,
        )

        return version

    def get_version_history(self):
        """Get all versions of this agent ordered by version number"""
        return self.versions.order_by("-version_number")


class AgentEpochConstraint(models.Model):
    """Per-agent rules every Epoch reads and may only narrow, never widen.

    Stored out of line from ``AgentDefinition`` because
    ``simulate_agent_definition`` is replicated to ClickHouse while Epoch
    constraints are Django control-plane state only. Absence of a row means
    safe defaults (Prompt and Tools only, model locked, no protected paths).
    """

    agent_definition = models.OneToOneField(
        AgentDefinition,
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="epoch_constraints_record",
    )
    constraints = models.JSONField(default=dict, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "simulate_agent_epoch_constraint"
        verbose_name = "Agent Epoch Constraint"
        verbose_name_plural = "Agent Epoch Constraints"

    def __str__(self) -> str:
        return f"Epoch constraints for {self.agent_definition_id}"


class ProviderCredentials(BaseModel):
    """Encrypted credential storage for voice providers.

    Centralises all provider credentials (VAPI, Retell, LiveKit) in one
    table with Fernet encryption at rest. One-to-one with AgentDefinition.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    class ProviderType(models.TextChoices):
        VAPI = "vapi", "Vapi"
        RETELL = "retell", "Retell"
        LIVEKIT = "livekit", "LiveKit"

    agent_version = models.OneToOneField(
        "simulate.AgentVersion",
        on_delete=models.CASCADE,
        related_name="credentials",
        null=True,
        blank=True,
    )
    agent_definition = models.OneToOneField(
        AgentDefinition,
        on_delete=models.CASCADE,
        related_name="credentials_legacy",
        null=True,
        blank=True,
    )
    provider_type = models.CharField(
        max_length=50,
        choices=ProviderType.choices,
    )

    # Encrypted credential fields (stored as enc::-prefixed ciphertext)
    api_key = models.TextField(blank=True, default="")
    api_secret = models.TextField(blank=True, default="")

    # Non-secret fields (plaintext)
    assistant_id = models.CharField(max_length=255, blank=True, default="")
    server_url = models.URLField(max_length=500, blank=True, default="")
    agent_name = models.CharField(max_length=255, blank=True, default="")
    config_json = models.JSONField(blank=True, null=True, default=dict)
    max_concurrency = models.PositiveIntegerField(blank=True, null=True, default=5)

    class Meta:
        db_table = "simulate_provider_credentials"
        verbose_name = "Provider Credentials"
        verbose_name_plural = "Provider Credentials"

    def __str__(self):
        target = self.agent_version or self.agent_definition
        return f"{self.provider_type} credentials for {target}"

    @classmethod
    def from_db(cls, db, field_names, values):
        from agentcc.services.credential_manager import mark_loaded_ciphertexts

        instance = super().from_db(db, field_names, values)
        mark_loaded_ciphertexts(instance, field_names, ("api_key", "api_secret"))
        return instance

    def save(self, *args, **kwargs):
        """Encrypt secrets before saving."""
        from agentcc.services.credential_manager import save_with_encrypted_fields

        save_with_encrypted_fields(
            self, ("api_key", "api_secret"), super().save, args, kwargs
        )

    def get_api_key(self) -> str:
        """Return decrypted API key."""
        from agentcc.services.credential_manager import decrypt_token

        return decrypt_token(self.api_key)

    def get_api_secret(self) -> str:
        """Return decrypted API secret."""
        from agentcc.services.credential_manager import decrypt_token

        return decrypt_token(self.api_secret)

    def get_masked_api_key(self) -> str:
        """Return masked API key for display."""
        from agentcc.services.credential_manager import mask_key

        return mask_key(self.get_api_key())

    def get_masked_api_secret(self) -> str:
        """Return masked API secret for display."""
        return "********" if self.api_secret else ""
