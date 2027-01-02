"""The values the agent list filters accept, apart from the queries they run."""

AGENT_SOURCE_VALUES = {
    "github": ("github",),
    "archive": ("archive",),
    "livekit": ("livekit",),
    "vapi": ("vapi",),
    "retell": ("retell",),
    "bland": ("bland",),
    "eleven_labs": ("eleven_labs",),
    "phone": ("phone",),
    "chat_endpoint": ("chat_endpoint",),
}
AGENT_SOURCE_FILTERS = tuple(AGENT_SOURCE_VALUES)
# In the order of the names the table shows for them: Bland.ai, Chat endpoint, ElevenLabs,
# GitHub, LiveKit, Phone, Retell, Upload, Vapi.
AGENT_SOURCES_BY_LABEL = (
    "bland",
    "chat_endpoint",
    "eleven_labs",
    "github",
    "livekit",
    "phone",
    "retell",
    "archive",
    "vapi",
)
AGENT_ENVIRONMENT_FILTERS = ("with", "without")
AGENT_OBSERVE_FILTERS = ("linked", "not_linked")
AGENT_OPTIONS_VIEW = "options"
AGENT_LIST_VIEWS = (AGENT_OPTIONS_VIEW,)
AGENT_ORDERING_FIELDS = (
    "agent_name",
    "agent_type",
    "source",
    "latest_version",
    "observe_project",
    "environment_count",
    "updated_at",
    "created_at",
)
AGENT_LIST_ORDERINGS = tuple(
    f"{sign}{field}" for field in AGENT_ORDERING_FIELDS for sign in ("", "-")
)
