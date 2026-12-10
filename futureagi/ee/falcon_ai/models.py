import uuid

import structlog
from django.db import models
from django.utils import timezone

from tfc.utils.base_model import BaseModel

logger = structlog.get_logger(__name__)

CONNECTOR_CHANGED = "The connector was changed while this was running. Try again."


class ConnectorChanged(RuntimeError):
    """The connector was changed (pointed at another server, or a newer
    sign-in was started) while a call to its server was running, so that
    call's results were not saved."""

    def __init__(self):
        super().__init__(CONNECTOR_CHANGED)


class Skill(BaseModel):
    """A behavior modifier for the Falcon AI agent loop.

    Skills extend the system prompt with domain-specific instructions,
    add specific tools to the loaded tool set, and provide few-shot
    trajectories showing the agent how to accomplish the task.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # Nullable — a NULL organization means this is a global builtin skill
    # visible to every org. Custom (user-created) skills always have a
    # non-null organization. See Meta.constraints for the uniqueness rule
    # that prevents duplicate global builtins.
    organization = models.ForeignKey(
        "accounts.Organization",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="falcon_skills",
    )
    workspace = models.ForeignKey(
        "accounts.Workspace",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="falcon_skills",
    )

    name = models.CharField(max_length=100)
    slug = models.SlugField(max_length=100)
    description = models.TextField(default="")
    icon = models.CharField(max_length=50, default="mdi:star")

    is_builtin = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)

    instructions = models.TextField(default="")  # Injected into system prompt
    tool_names = models.JSONField(default=list)  # List of tool names to load
    example_trajectories = models.JSONField(default=list)  # Few-shot examples
    trigger_phrases = models.JSONField(default=list)  # Auto-suggest keywords

    created_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )

    class Meta:
        ordering = ["-is_builtin", "name"]
        unique_together = [("organization", "slug")]
        constraints = [
            # Postgres treats NULLs as distinct in unique_together, which
            # would allow multiple global rows with the same slug. Enforce
            # global uniqueness explicitly via a partial unique index.
            models.UniqueConstraint(
                fields=["slug"],
                condition=models.Q(organization__isnull=True),
                name="unique_global_skill_slug",
            ),
        ]

    def __str__(self):
        return f"{self.name} ({'builtin' if self.is_builtin else 'custom'})"


class Conversation(BaseModel):
    """A chat conversation between a user and Falcon AI."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        "accounts.User",
        on_delete=models.CASCADE,
        related_name="falcon_conversations",
    )
    organization = models.ForeignKey(
        "accounts.Organization",
        on_delete=models.CASCADE,
        related_name="falcon_conversations",
    )
    workspace = models.ForeignKey(
        "accounts.Workspace",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="falcon_conversations",
    )
    title = models.CharField(max_length=255, default="New conversation")
    context_page = models.CharField(max_length=500, blank=True, default="")
    mode = models.CharField(max_length=30, blank=True, default="")
    metadata = models.JSONField(default=dict)
    active_skill = models.ForeignKey(
        "falcon_ai.Skill",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    # Context compaction — LLM-generated summary of older conversation turns
    context_summary = models.TextField(blank=True, default="")
    # SHA-256 of context_summary when compaction built it only from turns
    # that read no content from stored records (and from a clean previous
    # summary). Any other summary, including one from before this field or
    # from a previous release, counts as built from stored content
    # (ee.falcon_ai.tool_guard.summary_is_clean).
    clean_summary_sha256 = models.CharField(
        max_length=64, blank=True, default="", db_default=""
    )
    # SHA-256 of context_summary when compaction recorded that the turns it
    # summarized (or the previous summary) read content from stored records.
    # Recorded whatever settings.FALCON_MEMORY_REVIEW_GATE says; while it
    # matches and the gate is on, every turn of the chat starts with tools
    # that change data held (ee.falcon_ai.tool_guard.
    # summary_read_stored_content). A summary with neither hash (from before
    # these fields, or written by a previous release) holds nothing but is
    # not clean either.
    stored_summary_sha256 = models.CharField(
        max_length=64, blank=True, default="", db_default=""
    )
    # Approximate total tokens used in this conversation (updated after each turn)
    total_tokens = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"Conversation({self.id}, {self.title})"


class Message(BaseModel):
    """A single message within a Falcon AI conversation."""

    ROLE_CHOICES = [
        ("user", "User"),
        ("assistant", "Assistant"),
        ("system", "System"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation = models.ForeignKey(
        Conversation,
        on_delete=models.CASCADE,
        related_name="messages",
    )
    role = models.CharField(max_length=20, choices=ROLE_CHOICES)
    content = models.TextField(default="")
    thoughts = models.JSONField(default=list)
    tool_calls = models.JSONField(default=list)
    completion_card = models.JSONField(null=True, blank=True)
    files = models.JSONField(
        default=list, blank=True
    )  # [{id, name, size, content_type, url}]
    feedback = models.CharField(max_length=20, blank=True, default="")
    token_count = models.PositiveIntegerField(default=0)
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    model_used = models.CharField(max_length=100, blank=True, default="")
    latency_ms = models.PositiveIntegerField(default=0)
    # The turn brought content from stored records into the chat: an attached
    # file or image, a fetched web page (user message), or anything that held
    # changes in the turn, such as a skill members can edit, a member's
    # connector, unapproved memory (with the review gate on), a stored-content
    # tool result, or earlier messages in its context that carried such
    # content (assistant message). While the message is replayed, text the
    # assistant writes is not clean input; compaction reads it too, so a
    # summary built from such a turn is not clean and holds changes
    # (ee.falcon_ai.tool_guard.history_has_stored_content, summary_is_clean
    # and summary_read_stored_content). Rows from before it existed are False;
    # their attachments still count through ``files``.
    stored_content = models.BooleanField(default=False, db_default=False)

    class Meta:
        ordering = ["created_at"]

    def __str__(self):
        return f"Message({self.id}, {self.role})"


class FalconUsage(models.Model):
    """Tracks token usage and costs for Falcon AI interactions."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation = models.ForeignKey(
        Conversation,
        on_delete=models.CASCADE,
        related_name="usage_records",
    )
    organization = models.ForeignKey(
        "accounts.Organization",
        on_delete=models.CASCADE,
        related_name="falcon_usage",
    )
    workspace = models.ForeignKey(
        "accounts.Workspace",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="falcon_usage",
    )
    user = models.ForeignKey(
        "accounts.User",
        on_delete=models.CASCADE,
        related_name="falcon_usage",
    )
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    tool_calls_count = models.PositiveIntegerField(default=0)
    model_used = models.CharField(max_length=100)
    latency_ms = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"FalconUsage({self.id}, {self.model_used})"


class FalconMemory(BaseModel):
    """Stores workspace-scoped key-value memories for Falcon AI.

    Memories persist across conversations and are injected into the
    system prompt to give the agent context about the user's setup.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        "accounts.Organization",
        on_delete=models.CASCADE,
        related_name="falcon_memories",
    )
    workspace = models.ForeignKey(
        "accounts.Workspace",
        on_delete=models.CASCADE,
        related_name="falcon_memories",
    )

    key = models.CharField(max_length=200)
    value = models.TextField()
    source = models.CharField(
        max_length=20,
        choices=[
            ("user", "User requested"),
            ("agent", "Agent auto-saved"),
            ("init", "From /init command"),
        ],
        default="agent",
    )

    conversation = models.ForeignKey(
        "falcon_ai.Conversation",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    created_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="falcon_memories",
    )

    # Provenance (see ee.falcon_ai.memory_access). Memory text reaches every
    # later chat in the workspace, so a memory counts as trusted only while
    # every contribution came from an active organization Admin or Owner, or
    # from the user whose chat loads it.
    #
    # needs_review: set by any write from a member below Admin, and by any
    # assistant write in a turn that held changes or had other untrusted
    # input. A write by an active Admin or Owner from clean input clears it,
    # and so does an Admin or Owner approving the memory. Migration 0011 left
    # it set on rows from before this field whose writer was not an active
    # Admin or Owner, and rows a previous release inserts during a rollout or
    # after a rollback get True (database default). It holds changes in Falcon
    # chats only while settings.FALCON_MEMORY_REVIEW_GATE is on.
    needs_review = models.BooleanField(default=True, db_default=True)
    # One entry per write since the last approval or trusted write:
    # {"by": user id or None, "clean": False when the text came from an
    # assistant turn with untrusted input}.
    contributions = models.JSONField(default=list, db_default=[], blank=True)
    # SHA-256 of ``value`` as of the last write through
    # memory_access.save_memory_text or the last approval. A memory is trusted
    # only while it matches the current value, so text changed by anything
    # else (a previous release's pod, a direct update) is not trusted, and an
    # approval covers only the text the approver saw.
    value_sha256 = models.CharField(
        max_length=64, blank=True, default="", db_default=""
    )
    approved_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="approved_falcon_memories",
    )
    approved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        unique_together = [("workspace", "key")]

    def __str__(self):
        return f"{self.key}: {self.value[:50]}"


class MCPConnector(BaseModel):
    """An external MCP-compatible server connected to Falcon AI.

    Users can connect external MCP-compatible servers to extend
    the Falcon AI tool set with additional capabilities.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        "accounts.Organization",
        on_delete=models.CASCADE,
        related_name="falcon_mcp_connectors",
    )
    workspace = models.ForeignKey(
        "accounts.Workspace",
        on_delete=models.CASCADE,
        related_name="falcon_mcp_connectors",
    )

    name = models.CharField(max_length=100)
    server_url = models.URLField()
    transport = models.CharField(
        max_length=20,
        choices=[
            ("sse", "Server-Sent Events"),
            ("streamable_http", "Streamable HTTP"),
        ],
        default="streamable_http",
    )

    auth_type = models.CharField(
        max_length=20,
        choices=[
            ("none", "No Authentication"),
            ("api_key", "API Key"),
            ("bearer", "Bearer Token"),
            ("oauth", "OAuth 2.1"),
        ],
        default="none",
    )
    auth_header_name = models.CharField(
        max_length=100, blank=True, default="Authorization"
    )
    auth_header_value = models.TextField(
        blank=True, default=""
    )  # encrypted in production

    # OAuth 2.1 fields
    oauth_client_id = models.CharField(max_length=500, blank=True, default="")
    oauth_client_secret = models.TextField(blank=True, default="")
    oauth_server_metadata = models.JSONField(default=dict, blank=True)
    oauth_access_token = models.TextField(blank=True, default="")
    oauth_refresh_token = models.TextField(blank=True, default="")
    oauth_token_expires_at = models.DateTimeField(null=True, blank=True)
    oauth_code_verifier = models.CharField(max_length=200, blank=True, default="")
    oauth_state = models.CharField(max_length=200, blank=True, default="")

    is_active = models.BooleanField(default=True)
    is_verified = models.BooleanField(default=False)

    discovered_tools = models.JSONField(
        default=list
    )  # Cached tool schemas from discovery
    enabled_tool_names = models.JSONField(default=list)  # User-selected subset

    last_discovery_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default="")

    created_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    # Who last changed the connector's URL, auth, headers or tool list (every
    # edit path in ee.falcon_ai.views_connectors sets it). Audit only: trust
    # follows the approval below.
    last_edited_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="edited_falcon_mcp_connectors",
    )
    # The content an Admin or Owner approved: SHA-256 over every field the
    # model sees through this connector (mcp_tools.connector_content_hash).
    # The connector is trusted only while its current content still has this
    # hash and approved_by is an active Admin or Owner of its organization
    # (mcp_tools.connector_is_trusted). Any change by any path (a member's
    # edit, a rediscovery, a previous release's pod) changes the hash, so the
    # connector is untrusted until an Admin or Owner approves it again: with
    # the approve endpoint, or by their own create, or their own edit of a
    # connector that was trusted just before (ee.falcon_ai.views_connectors).
    # An untrusted connector holds changes in chats only while
    # settings.FALCON_MEMORY_REVIEW_GATE is on.
    approved_hash = models.CharField(
        max_length=64, blank=True, default="", db_default=""
    )
    approved_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="approved_falcon_mcp_connectors",
    )
    approved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        unique_together = [("workspace", "name")]

    def __str__(self):
        return f"{self.name} ({self.server_url})"

    @staticmethod
    def credentials_follow_url(old, new) -> bool:
        """Whether moving from ``old`` to ``new`` drops the stored credentials.

        ``old`` and ``new`` are ``(server_url, transport)`` pairs. Any change to
        either counts, a change of path alone included: credentials are bound
        to the exact configured URL. They are never sent on to another server,
        nor to another path on the same one (a connector holding credentials
        is called at its configured URL only).
        """
        return tuple(old) != tuple(new)

    def clear_credentials(self, *, keep_header_value: bool = False) -> list[str]:
        """Forget the credentials that belong to the current server.

        Clears the OAuth tokens and their expiry, any OAuth sign-in still in
        progress (verifier and state), and the client registration and server
        metadata from that server's authorization server, so the next sign-in
        starts again from discovery. Clears ``auth_header_value`` too, unless
        ``keep_header_value`` is set (the caller is storing a new one).

        Nothing is saved; returns the cleared field names for ``update_fields``.
        """
        self.oauth_access_token = ""
        self.oauth_refresh_token = ""
        self.oauth_token_expires_at = None
        self.oauth_code_verifier = ""
        self.oauth_state = ""
        self.oauth_client_id = ""
        self.oauth_client_secret = ""
        self.oauth_server_metadata = {}
        cleared = [
            "oauth_access_token",
            "oauth_refresh_token",
            "oauth_token_expires_at",
            "oauth_code_verifier",
            "oauth_state",
            "oauth_client_id",
            "oauth_client_secret",
            "oauth_server_metadata",
        ]
        if not keep_header_value:
            self.auth_header_value = ""
            cleared.append("auth_header_value")
        return cleared

    def reset_verification(self) -> list[str]:
        """Forget what was learned from the current server: verification and the
        discovered and enabled tools, so the connector is not offered again
        until a fresh discovery against its new server.

        Nothing is saved; returns the reset field names for ``update_fields``.
        """
        self.is_verified = False
        self.discovered_tools = []
        self.enabled_tool_names = []
        self.last_discovery_at = None
        return [
            "is_verified",
            "discovered_tools",
            "enabled_tool_names",
            "last_discovery_at",
        ]

    def save_if_target_unchanged(self, loaded_target, fields, expected=None) -> bool:
        """Save ``fields`` only while the row still points at ``loaded_target``.

        ``loaded_target`` is the ``(server_url, transport)`` pair read before
        any call to the server. ``expected`` maps further fields to the values
        they must still hold (for example the sign-in state a callback
        answers). The values written are this object's current ones, in the
        form they are stored (already encrypted where they are).

        When the row no longer matches (it was changed in the meantime) or is
        gone, nothing is written, this object's credentials are cleared in
        memory so nothing from the old server is used further, and False is
        returned.
        """
        server_url, transport = loaded_target
        now = timezone.now()
        values = {field: getattr(self, field) for field in fields}
        values["updated_at"] = now
        written = MCPConnector.no_workspace_objects.filter(
            pk=self.pk, server_url=server_url, transport=transport, **(expected or {})
        ).update(**values)
        if written:
            self.updated_at = now
            return True
        logger.warning("mcp_connector_target_changed", connector_id=str(self.pk))
        self.clear_credentials()
        return False


class FalconFile(models.Model):
    """A file uploaded by a user in a Falcon AI conversation."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        "accounts.Organization",
        on_delete=models.CASCADE,
        related_name="falcon_files",
    )
    workspace = models.ForeignKey(
        "accounts.Workspace",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="falcon_files",
    )
    user = models.ForeignKey(
        "accounts.User",
        on_delete=models.CASCADE,
        related_name="falcon_files",
    )

    name = models.CharField(max_length=500)  # original filename
    size = models.PositiveIntegerField(default=0)  # bytes
    content_type = models.CharField(max_length=100, default="")
    storage_key = models.CharField(max_length=500)  # MinIO object key
    storage_url = models.URLField(max_length=1000, blank=True, default="")

    # Extracted text content for LLM context
    text_content = models.TextField(blank=True, default="")

    conversation = models.ForeignKey(
        "falcon_ai.Conversation",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="uploaded_files",
    )
    message = models.ForeignKey(
        "falcon_ai.Message",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="uploaded_files",
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.name
