"""Request and response shapes of the release API (`environment-releases.md` §7.6)."""

import re

from rest_framework import serializers

from simulate.constants.harness_environment import (
    ADAPTATION_STATES,
    AGENT_TYPE_CHAT,
    AGENT_TYPE_VOICE,
    FIT_PROGRESS_ID_PATTERN,
    SYNTHETIC_MODALITIES,
    SYNTHETIC_MODALITY_SPEECH_ASR,
)
from simulate.credential_validation import check_credential_values
from simulate.serializers.harness_image_world import (
    HarnessReleaseContainerImageSerializer,
)
from simulate.serializers.harness_job import (
    CREDENTIAL_VALUE_MAX_CHARS,
    HOSTED_AGENT_MODELS,
    HarnessAgentSerializer,
    is_valid_hosted_agent_model,
)
from simulate.serializers.harness_source_review import (
    HarnessDesignSourceSelectionSerializer,
)
from simulate.services.harness_catalogue import (
    AGENT_TYPE_LABELS,
    CATEGORY_LABELS,
    RELEASE_STATUS_LABELS,
    RL_ACCESS_LABELS,
    SORT_OPTIONS,
    SOURCE_LABELS,
    SPLIT_LABELS,
    SUPPORT_LABELS,
    TASK_TYPE_LABELS,
)


class HarnessReleaseParentSerializer(serializers.Serializer):
    digest = serializers.CharField()
    name = serializers.CharField()


class HarnessReleaseToolSerializer(serializers.Serializer):
    name = serializers.CharField()
    description = serializers.CharField(allow_blank=True)
    mutates_state = serializers.BooleanField()


class HarnessReleasePolicyParameterSerializer(serializers.Serializer):
    name = serializers.CharField()
    type = serializers.ChoiceField(choices=("string", "integer", "number", "boolean"))
    default = serializers.JSONField(allow_null=True)
    allowed = serializers.ListField(child=serializers.JSONField(), allow_null=True)


class HarnessReleaseAgentRuleSerializer(serializers.Serializer):
    id = serializers.CharField()
    text = serializers.CharField(allow_blank=True)


class HarnessReleasePolicySerializer(serializers.Serializer):
    parameters = HarnessReleasePolicyParameterSerializer(many=True)
    agent_rules = HarnessReleaseAgentRuleSerializer(many=True)


class HarnessSuiteOriginsSerializer(serializers.Serializer):
    base = serializers.IntegerField()
    specialized = serializers.IntegerField()
    custom = serializers.IntegerField()


class HarnessReleaseLockSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    digest = serializers.CharField()
    locked_at = serializers.DateTimeField()
    train = serializers.IntegerField(min_value=0)
    test = serializers.IntegerField(min_value=0)
    scorer_digest = serializers.CharField()
    rl_access = serializers.BooleanField()


class HarnessSuiteSummarySerializer(serializers.Serializer):
    id = serializers.UUIDField()
    digest = serializers.CharField()
    name = serializers.CharField()
    scenario_count = serializers.IntegerField()
    origins = HarnessSuiteOriginsSerializer()
    policy_profile = serializers.JSONField()
    lock = HarnessReleaseLockSerializer(allow_null=True)


class HarnessReleaseProvenanceSerializer(serializers.Serializer):
    target = serializers.CharField(
        help_text="`table:<name>` for imported rows, else the attached file's path."
    )
    document = serializers.CharField()
    part = serializers.CharField(required=False, allow_blank=True)
    sha256 = serializers.CharField()
    rows = serializers.IntegerField(required=False, allow_null=True)
    replaced = serializers.IntegerField(
        required=False, help_text="Personal details replaced with made-up ones."
    )


class HarnessReleaseAppSerializer(serializers.Serializer):
    capability = serializers.CharField()
    server = serializers.CharField()
    tools = serializers.ListField(child=serializers.CharField())
    records = serializers.IntegerField()


class HarnessReleaseCatalogueSerializer(serializers.Serializer):
    """What a catalogue card and a ready environment's World tab show, sealed into the release
    from its package (title, first sentence, seeded records per table, attached apps, example
    requests from its first scenarios)."""

    title = serializers.CharField()
    summary = serializers.CharField(allow_blank=True)
    channel = serializers.ChoiceField(choices=("chat", "voice"))
    records = serializers.DictField(child=serializers.IntegerField())
    apps = HarnessReleaseAppSerializer(many=True)
    example_requests = serializers.ListField(child=serializers.CharField())


class HarnessReleaseSourceSerializer(serializers.Serializer):
    """The ready environment a private copy was made from."""

    digest = serializers.CharField()
    name = serializers.CharField()
    title = serializers.CharField(allow_null=True)


class HarnessReleaseSerializer(serializers.Serializer):
    """An environment release an organization may compose: a system release or its own."""

    id = serializers.UUIDField()
    digest = serializers.CharField()
    name = serializers.CharField()
    system = serializers.BooleanField()
    visibility = serializers.CharField(required=False)
    parent = HarnessReleaseParentSerializer(allow_null=True)
    provenance = HarnessReleaseProvenanceSerializer(many=True)
    tools = HarnessReleaseToolSerializer(many=True)
    policy = HarnessReleasePolicySerializer()
    suites = HarnessSuiteSummarySerializer(many=True)
    catalogue = HarnessReleaseCatalogueSerializer(
        allow_null=True,
        help_text="Null for a release sealed before catalogue metadata existed.",
    )
    derived_from = HarnessReleaseSourceSerializer(
        allow_null=True,
        help_text="For a private copy, the ready environment it was customized from.",
    )
    container_image = HarnessReleaseContainerImageSerializer(
        allow_null=True,
        required=False,
        help_text="Pinned container image provenance when built from a container image.",
    )
    benchmark_release = serializers.DictField(
        allow_null=True,
        required=False,
    )


class HarnessReleaseListResponseSerializer(serializers.Serializer):
    results = HarnessReleaseSerializer(many=True)


def _parallelism_field() -> serializers.IntegerField:
    return serializers.IntegerField(
        min_value=1,
        max_value=8,
        required=False,
        help_text=(
            "Worlds the composition's runs use side by side; admission may lower it. "
            "Omitted: as many as this deployment admits."
        ),
    )


class HarnessReleaseAgentRequestSerializer(serializers.Serializer):
    """Which agent version is bound, and how its hosted agent is reached (as in a hosted job)."""

    suite_id = serializers.UUIDField(
        required=False,
        help_text="The ready environment's suite. Optional with environment_id.",
    )
    environment_id = serializers.UUIDField(
        required=False,
        help_text=(
            "Connect the agent onto this finished Build from scratch environment instead of "
            "making a new one; it is adapted to the suite that environment runs, and replaces "
            "an agent connected before."
        ),
    )
    agent_version_id = serializers.UUIDField()
    agent = HarnessAgentSerializer(
        required=False,
        help_text=(
            "How the hosted agent is reached. Omitted for an agent connected on the Agents "
            "page: its provider, agent id and stored key are read from the version."
        ),
    )
    credential_values = serializers.DictField(
        child=serializers.CharField(
            max_length=CREDENTIAL_VALUE_MAX_CHARS, trim_whitespace=False
        ),
        required=False,
        write_only=True,
    )
    name = serializers.CharField(max_length=255)
    idempotency_key = serializers.CharField(max_length=255)
    parallelism = _parallelism_field()
    pairing = serializers.DictField(
        child=serializers.CharField(allow_null=True),
        required=False,
        help_text="World tool to the agent tool it is paired with, as the person reviewed it.",
    )
    mode = serializers.ChoiceField(
        choices=("review", "run"),
        default="review",
        help_text=(
            "review: the builder drafts the binding and the person approves its design. run: "
            "the binding is drafted and checked without a session, then the measurable cases run."
        ),
    )

    def validate_credential_values(self, value):
        problems = check_credential_values(value)
        if problems:
            raise serializers.ValidationError(problems)
        return value

    def validate(self, attrs):
        if not attrs.get("suite_id") and not attrs.get("environment_id"):
            raise serializers.ValidationError(
                {"suite_id": "suite_id or environment_id is required"}
            )
        return attrs


class HarnessReleaseCustomizeRequestSerializer(serializers.Serializer):
    """A private copy of a ready environment with the person's change (contract §7.5's
    design, started from the ready world). No agent: the copy is the organization's own release,
    used with any agent once it is sealed."""

    suite_id = serializers.UUIDField()
    name = serializers.CharField(max_length=255)
    change = serializers.CharField(
        max_length=4000,
        required=False,
        allow_blank=True,
        default="",
        help_text="What should change in the copy, in the person's words.",
    )
    source_selection = HarnessDesignSourceSelectionSerializer(required=False)
    idempotency_key = serializers.CharField(max_length=255)

    def validate(self, attrs):
        selection = attrs.get("source_selection")
        if selection is not None and not (
            selection["document_ids"] or selection["knowledge_base"]
        ):
            raise serializers.ValidationError("Choose files or organization knowledge.")
        if not attrs["change"].strip() and not selection:
            raise serializers.ValidationError("Describe a change or attach sources.")
        return attrs


class _HostedAgentModelField(serializers.ChoiceField):
    """Accepts curated hosted models as well as self-hosted gateway model IDs."""

    def to_internal_value(self, data):
        if isinstance(data, str):
            cleaned = data.strip()
            if is_valid_hosted_agent_model(cleaned):
                return cleaned
        self.fail("invalid_choice", input=data)


class HarnessHostedAgentRequestSerializer(serializers.Serializer):
    """Our own agent on a release suite (contract §6.4): its spec and the suite it runs on."""

    suite_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text="The ready environment's suite. Optional with environment_id.",
    )
    environment_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text=(
            "Attach our hosted agent onto this finished Build from scratch environment "
            "instead of making a new one; it binds to the suite that environment runs, "
            "and replaces an agent connected before."
        ),
    )
    name = serializers.CharField(max_length=255)
    instructions = serializers.CharField(max_length=65536)
    model = _HostedAgentModelField(choices=HOSTED_AGENT_MODELS)
    idempotency_key = serializers.CharField(max_length=255)
    parallelism = _parallelism_field()

    def validate(self, attrs):
        if not attrs.get("suite_id") and not attrs.get("environment_id"):
            raise serializers.ValidationError(
                {"suite_id": "suite_id or environment_id is required"}
            )
        return attrs


class HarnessHostedAgentResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="The composition, an environment id.")
    agent_version_id = serializers.UUIDField()


SYNTHESIS_DIFFICULTY_CHOICES: tuple[str, ...] = ("easy", "medium", "hard", "mixed")
SYNTHESIS_TTS_BACKEND_CHOICES: tuple[str, ...] = (
    "auto",
    "vertex",
    "gemini",
    "cartesia",
)
_EXCLUDED_TTS_BACKENDS: frozenset[str] = frozenset(
    {"elevenlabs", "eleven_labs", "eleven-labs", "11labs"}
)
_ELEVENLABS_REJECTION_MESSAGE = "ElevenLabs is excluded due to Terms of Service prohibiting ML dataset/training use."


def _default_synthesis_languages() -> list[str]:
    return ["en"]


class _SynthesisTtsBackendField(serializers.ChoiceField):
    """ChoiceField that explicitly rejects ElevenLabs with a clear ToS explanation."""

    def to_internal_value(self, data):
        if isinstance(data, str):
            cleaned = data.strip().lower()
            normalized = re.sub(r"[^a-z0-9]", "", cleaned)
            if (
                cleaned in _EXCLUDED_TTS_BACKENDS
                or "elevenlabs" in normalized
                or normalized == "11labs"
            ):
                raise serializers.ValidationError(_ELEVENLABS_REJECTION_MESSAGE)
            return super().to_internal_value(cleaned)
        return super().to_internal_value(data)


class SynthesisConfigSerializer(serializers.Serializer):
    """Synthesis knobs for synthetic modality environment/corpus designs."""

    domain = serializers.CharField(
        required=False, allow_blank=False, allow_null=True, max_length=128
    )
    count = serializers.IntegerField(default=100, min_value=1, max_value=2000)
    seed = serializers.IntegerField(default=42)
    languages = serializers.ListField(
        child=serializers.CharField(max_length=32),
        default=_default_synthesis_languages,
        required=False,
        min_length=1,
        max_length=32,
    )
    difficulty = serializers.ChoiceField(
        choices=SYNTHESIS_DIFFICULTY_CHOICES,
        default="mixed",
        required=False,
    )
    tts_backend = _SynthesisTtsBackendField(
        choices=SYNTHESIS_TTS_BACKEND_CHOICES,
        default="auto",
        required=False,
    )
    perturb_profile = serializers.CharField(
        required=False, allow_blank=False, allow_null=True, max_length=64
    )
    field_schema = serializers.DictField(required=False, allow_null=True)

    def validate_languages(self, value: list[str]) -> list[str]:
        cleaned = [
            item.strip() for item in value if isinstance(item, str) and item.strip()
        ]
        if not cleaned or len(cleaned) != len(value):
            raise serializers.ValidationError(
                "languages must contain non-empty language codes."
            )
        return cleaned


class HarnessDesignRequestSerializer(serializers.Serializer):
    """A design (contract §7.9): requirements, and optionally a root template and documents."""

    name = serializers.CharField(max_length=255)
    requirements = serializers.CharField(max_length=20000)
    personal_data_mode = serializers.ChoiceField(
        choices=("none", "synthetic_replace", "keep"), required=False
    )
    modality = serializers.ChoiceField(
        choices=(AGENT_TYPE_CHAT, AGENT_TYPE_VOICE, *SYNTHETIC_MODALITIES),
        required=False,
        allow_null=True,
        default=None,
    )
    synthesis = SynthesisConfigSerializer(required=False)
    template_suite_id = serializers.UUIDField(required=False, allow_null=True)
    source_selection = HarnessDesignSourceSelectionSerializer(required=False)
    target_table = serializers.CharField(required=False, max_length=255)
    document_ids = serializers.ListField(
        child=serializers.UUIDField(), required=False, max_length=100
    )
    idempotency_key = serializers.CharField(max_length=255)

    def validate(self, attrs):
        if "source_selection" in attrs:
            selection = attrs["source_selection"]
            if "document_ids" in attrs or not (
                selection["document_ids"] or selection["knowledge_base"]
            ):
                raise serializers.ValidationError(
                    "Choose files or organization knowledge in source_selection."
                )
        if "target_table" in attrs and not (
            attrs.get("template_suite_id")
            and (attrs.get("source_selection") or attrs.get("document_ids"))
        ):
            raise serializers.ValidationError(
                "A destination table requires a template and selected sources."
            )
        modality = attrs.get("modality")
        if "synthesis" in attrs and modality not in SYNTHETIC_MODALITIES:
            raise serializers.ValidationError(
                {
                    "synthesis": (
                        "synthesis configuration requires a synthetic modality "
                        f"({', '.join(SYNTHETIC_MODALITIES)})."
                    )
                }
            )
        if "synthesis" in attrs and modality != SYNTHETIC_MODALITY_SPEECH_ASR:
            tts_backend = attrs["synthesis"].get("tts_backend", "auto")
            if tts_backend != "auto":
                raise serializers.ValidationError(
                    {
                        "synthesis": {
                            "tts_backend": (
                                "tts_backend may only be configured when modality is 'speech_asr'."
                            )
                        }
                    }
                )
        return attrs


class HarnessDesignContinueRequestSerializer(serializers.Serializer):
    idempotency_key = serializers.CharField(max_length=255)
    document_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        allow_empty=True,
        max_length=100,
        help_text="Optional additional uploaded design document IDs to attach when continuing a design.",
    )


class HarnessDesignDocumentResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    content_type = serializers.CharField()
    sha256 = serializers.CharField()
    size = serializers.IntegerField()


class HarnessReleaseFitRequestSerializer(serializers.Serializer):
    suite_id = serializers.UUIDField()
    agent_version_id = serializers.UUIDField()
    retry_reading = serializers.BooleanField(required=False, default=False)
    pairing = serializers.DictField(
        child=serializers.CharField(allow_null=True), required=False
    )
    # Any short id the page makes: a UUID where the browser can make one, else another random
    # key (`crypto.randomUUID` is missing outside secure contexts), so the fit never fails on it.
    progress_id = serializers.RegexField(
        FIT_PROGRESS_ID_PATTERN,
        max_length=64,
        required=False,
        help_text="An id the page makes, to read this fit's steps while it runs "
        "(`GET harness-releases/fit/progress/{progress_id}/`): up to 64 letters, digits, "
        "dashes or underscores.",
    )


class HarnessReleaseFitStepSerializer(serializers.Serializer):
    key = serializers.ChoiceField(choices=("agent", "map", "count"))
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own
    state = serializers.ChoiceField(
        choices=("pending", "running", "done", "skipped", "failed")
    )
    detail = serializers.CharField(
        allow_null=True,
        help_text="What the step found, or why it failed.",
    )


class HarnessReleaseFitProgressSerializer(serializers.Serializer):
    """Where a fit has got: every step, how many are finished, the one under way."""

    steps = HarnessReleaseFitStepSerializer(many=True)
    done = serializers.IntegerField()
    total = serializers.IntegerField()
    current = serializers.CharField(allow_null=True)
    failed = serializers.BooleanField()


class HarnessReleaseFitRowSerializer(serializers.Serializer):
    world = serializers.CharField()
    agent = serializers.CharField(allow_null=True)
    kind = serializers.ChoiceField(choices=("matched", "mapped", "missing"))
    missing_fields = serializers.ListField(
        child=serializers.CharField(),
        help_text="Required fields with no corresponding declared agent argument. Pairing alone is not proof of compatibility.",
    )


class HarnessReleaseFitToolSerializer(serializers.Serializer):
    name = serializers.CharField()
    description = serializers.CharField(allow_null=True, required=False)


class HarnessReleaseFitCaseSerializer(serializers.Serializer):
    key = serializers.CharField()
    title = serializers.CharField()


class HarnessReleaseFitAgentSerializer(serializers.Serializer):
    name = serializers.CharField()
    version = serializers.CharField()


class HarnessReleaseSplitCountSerializer(serializers.Serializer):
    runnable = serializers.IntegerField()
    total = serializers.IntegerField()


class HarnessReleaseSplitCoverageSerializer(serializers.Serializer):
    train = HarnessReleaseSplitCountSerializer()
    test = HarnessReleaseSplitCountSerializer()


class HarnessReleaseFitResponseSerializer(serializers.Serializer):
    """How the agent fits the release before anything is built."""

    requires_mapping_review = serializers.BooleanField(
        help_text="A paired route lacks required inputs. Review or change the mapping before running; these cases cannot be silently excluded."
    )
    split_coverage = HarnessReleaseSplitCoverageSerializer(allow_null=True)
    agent = HarnessReleaseFitAgentSerializer()
    agent_tools = HarnessReleaseFitToolSerializer(many=True)
    rows = HarnessReleaseFitRowSerializer(many=True)
    platform_actions = HarnessReleaseFitToolSerializer(many=True)
    total = serializers.IntegerField()
    unmeasured = HarnessReleaseFitCaseSerializer(many=True)


class HarnessReleaseConflictSerializer(serializers.Serializer):
    rule = serializers.CharField()
    policy = serializers.CharField(help_text="The rule as the world states it.")
    agent = serializers.CharField(help_text="The agent's instruction, quoted.")


class HarnessReleaseConflictsResponseSerializer(serializers.Serializer):
    """Where the agent's instructions conflict with the rules the world grades it on."""

    checked = serializers.BooleanField(
        help_text="False when the instructions couldn't be read against the rules yet."
    )
    conflicts = HarnessReleaseConflictSerializer(many=True)


class HarnessAdaptationWorldSerializer(serializers.Serializer):
    name = serializers.CharField()
    title = serializers.CharField()
    summary = serializers.CharField(allow_blank=True)
    channel = serializers.CharField()
    release = serializers.CharField(help_text="The release's digest.")
    records = serializers.DictField(child=serializers.IntegerField())
    tools = HarnessReleaseFitToolSerializer(many=True)
    rules = HarnessReleaseAgentRuleSerializer(many=True)
    people = serializers.ListField(child=serializers.CharField())


class HarnessAdaptationCaseSerializer(serializers.Serializer):
    key = serializers.CharField()
    title = serializers.CharField()


class HarnessAdaptationDesignSerializer(serializers.Serializer):
    """An adaptation's design, as Review the design shows it before anything is built."""

    state = serializers.ChoiceField(
        choices=ADAPTATION_STATES,
        help_text=(
            "checking: the mapping is still being checked on every case; awaiting_approval: "
            "Approve and build may be pressed; building: approved; ready: the environment exists."
        ),
    )
    failure = serializers.JSONField(allow_null=True)
    retry = serializers.JSONField(
        required=False,
        allow_null=True,
        help_text=(
            "For a failed adaptation: the request that starts it again (POST "
            "harness-adaptations/ with a new idempotency_key). Null otherwise."
        ),
    )
    composition_id = serializers.UUIDField(allow_null=True)
    recovery = serializers.JSONField(
        required=False,
        allow_null=True,
        help_text="Proof blocker awaiting a user decision; never final approval.",
    )
    ready_environment_id = serializers.UUIDField(
        required=False,
        help_text="Ready release to use for a fresh adaptation with a revised agent or pairing.",
    )
    agent = HarnessReleaseFitAgentSerializer()
    world = HarnessAdaptationWorldSerializer()
    suite = serializers.CharField()
    scenarios = HarnessAdaptationCaseSerializer(many=True)
    fit = HarnessReleaseFitResponseSerializer()
    conflicts = HarnessReleaseConflictsResponseSerializer()
    check = serializers.JSONField(
        allow_null=True,
        help_text="What checking the mapping on every case found, once it has: the approval's data.",
    )


class HarnessAdaptationApprovedSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="The adaptation that was approved.")


class HarnessCatalogueQuerySerializer(serializers.Serializer):
    """Filter, search and sort parameters for the unified environment catalogue."""

    q = serializers.CharField(required=False, allow_blank=True, max_length=200)
    agent_type = serializers.ChoiceField(
        choices=tuple(AGENT_TYPE_LABELS), required=False, allow_blank=True
    )
    task_type = serializers.ChoiceField(
        choices=tuple(TASK_TYPE_LABELS), required=False, allow_blank=True
    )
    category = serializers.ChoiceField(
        choices=tuple(CATEGORY_LABELS), required=False, allow_blank=True
    )
    support = serializers.ChoiceField(
        choices=tuple(SUPPORT_LABELS), required=False, allow_blank=True
    )
    split = serializers.ChoiceField(
        choices=tuple(SPLIT_LABELS), required=False, allow_blank=True
    )
    source = serializers.ChoiceField(  # type: ignore[assignment]
        choices=tuple(SOURCE_LABELS), required=False, allow_blank=True
    )
    release = serializers.ChoiceField(
        choices=tuple(RELEASE_STATUS_LABELS), required=False, allow_blank=True
    )
    sort = serializers.ChoiceField(
        choices=SORT_OPTIONS, required=False, default="most_used"
    )


class HarnessCatalogueFacetOptionSerializer(serializers.Serializer):
    value = serializers.CharField()
    label = serializers.CharField()  # type: ignore[assignment]
    count = serializers.IntegerField()


class HarnessCatalogueFacetsSerializer(serializers.Serializer):
    agent_type = HarnessCatalogueFacetOptionSerializer(many=True)
    task_type = HarnessCatalogueFacetOptionSerializer(many=True)
    category = HarnessCatalogueFacetOptionSerializer(many=True)
    support = HarnessCatalogueFacetOptionSerializer(many=True)
    split = HarnessCatalogueFacetOptionSerializer(many=True)
    source = HarnessCatalogueFacetOptionSerializer(many=True)  # type: ignore[assignment]
    release = HarnessCatalogueFacetOptionSerializer(many=True)


class HarnessCatalogueEntrySerializer(serializers.Serializer):
    id = serializers.CharField()
    entry_key = serializers.CharField()
    name = serializers.CharField()
    tagline = serializers.CharField(allow_blank=True)
    description = serializers.CharField(allow_blank=True)
    source_kind = serializers.ChoiceField(choices=tuple(SOURCE_LABELS))
    source_label = serializers.CharField()
    source_host = serializers.CharField()
    source_url = serializers.URLField(allow_null=True)
    agent_type = serializers.ChoiceField(
        choices=tuple(AGENT_TYPE_LABELS), allow_null=True
    )
    agent_type_label = serializers.CharField(allow_null=True)
    task_type = serializers.ChoiceField(
        choices=tuple(TASK_TYPE_LABELS), allow_null=True
    )
    task_type_label = serializers.CharField(allow_null=True)
    category = serializers.ChoiceField(choices=tuple(CATEGORY_LABELS), allow_null=True)
    category_label = serializers.CharField(allow_null=True)
    support_status = serializers.ChoiceField(choices=tuple(SUPPORT_LABELS))
    support_label = serializers.CharField()
    support_note = serializers.CharField(allow_blank=True)
    can_run = serializers.BooleanField()
    tasks_count = serializers.IntegerField(allow_null=True)
    splits = serializers.ListField(
        child=serializers.ChoiceField(choices=tuple(SPLIT_LABELS))
    )
    split_counts = serializers.DictField(child=serializers.IntegerField())
    rl_access = serializers.ChoiceField(choices=tuple(RL_ACCESS_LABELS))
    rl_access_label = serializers.CharField()
    release_version = serializers.CharField(allow_null=True)
    release_status = serializers.ChoiceField(choices=tuple(RELEASE_STATUS_LABELS))
    release_status_label = serializers.CharField()
    usage_count = serializers.IntegerField()
    interest_count = serializers.IntegerField()
    user_requested = serializers.BooleanField()
    is_user_added = serializers.BooleanField()
    system = serializers.BooleanField()
    created_at = serializers.DateTimeField(allow_null=True)
    release = HarnessReleaseSerializer(allow_null=True)
    license_spdx = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    license_label = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    commercial_use = serializers.BooleanField(required=False, allow_null=True)
    backed_task_count = serializers.IntegerField(required=False, allow_null=True)
    upstream_total_tasks = serializers.IntegerField(required=False, allow_null=True)
    evaluation_only = serializers.BooleanField(required=False, allow_null=True)
    domain = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    module = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    attribution = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )


class HarnessCatalogueListResponseSerializer(serializers.Serializer):
    results = HarnessCatalogueEntrySerializer(many=True)
    total = serializers.IntegerField()
    filtered_total = serializers.IntegerField()
    facets = HarnessCatalogueFacetsSerializer()


class HarnessCatalogueAddLinkRequestSerializer(serializers.Serializer):
    url = serializers.CharField(max_length=1024, allow_blank=True)


class HarnessCatalogueAddLinkResponseSerializer(serializers.Serializer):
    entry = HarnessCatalogueEntrySerializer()
    created = serializers.BooleanField()


class HarnessCatalogueInterestRequestSerializer(serializers.Serializer):
    entry_key = serializers.CharField(max_length=255)


class HarnessCatalogueInterestResponseSerializer(serializers.Serializer):
    entry_key = serializers.CharField()
    requested = serializers.BooleanField()
    interest_count = serializers.IntegerField()
