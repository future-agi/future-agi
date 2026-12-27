"""The evidence import contract: Observe sessions or calls, dataset rows or
transcripts frozen for an environment, and the bundle a person reviews before a
test is drafted from them."""

from typing import get_args
from uuid import UUID

from rest_framework import serializers

from model_hub.serializers.annotation_queues import SelectionSerializer
from simulate.models import EvidenceImport, EvidenceImportCase
from simulate.pydantic_schemas.evidence_import import (
    ColumnRole,
    DatasetColumns,
    RedactedEntity,
    ReproductionStatus,
    columns_from_roles,
)
from simulate.selectors.dataset_evidence import MAX_LABEL_COLUMNS
from simulate.selectors.evidence_import import (
    DRAFT_BATCH,
    MAX_IMPORT_CASES,
    MAX_IMPORT_SOURCES,
    MAX_IMPORTED_IDS,
    MAX_IMPORTED_ROWS,
    MAX_SOURCES,
)
from simulate.serializers.agent_fix import (
    AgentFixFailureSerializer,
    AgentFixIssueDefaultsSerializer,
    AgentFixIssueRunSerializer,
)
from simulate.serializers.harness_environment import (
    HarnessEnvironmentScenarioActorActionSerializer,
    HarnessEnvironmentScenarioCallActorSerializer,
)
from simulate.utils.transcript_parse import FORMATS, MAX_TRANSCRIPT_CHARS
from tfc.utils.serializer_fields import JsonValueField
from tracer.serializers.topics_loop import TopicSourceSerializer

# unreadable: recorded, but could not be read; missing: not recorded.
PART_STATUSES = ("present", "partial", "truncated", "missing", "unreadable")
TRANSCRIPT_NAME_CHARS = 120
COLUMN_ROLES = get_args(ColumnRole)
SUITE_CHARS = 120
MAX_TAGS = 10
TAG_CHARS = 40
REJECT_REASON_CHARS = 255
SHOWS = ("failure", "success", "partial")


class EvidenceTranscriptInputSerializer(serializers.Serializer):
    name = serializers.CharField(
        max_length=TRANSCRIPT_NAME_CHARS,
        help_text="What the person calls it, such as the file's name; redacted "
        "before it is stored.",
    )
    format = serializers.ChoiceField(
        choices=FORMATS,
        help_text='json: a list of {role, content} messages, or {"messages": '
        '[...]}. text: lines that start "User:" or "Agent:". csv: a header with '
        "a role column and a text column.",
    )
    text = serializers.CharField(
        max_length=MAX_TRANSCRIPT_CHARS,
        trim_whitespace=False,
        help_text="The transcript as pasted or uploaded.",
    )


class EvidenceDatasetColumnsSerializer(serializers.Serializer):
    """Which of a dataset's columns its rows are read through, by id: either
    ``roles`` (each column's role in the scenario) or the older
    ``conversation`` / ``labels`` / ``expected`` picks."""

    roles = serializers.DictField(
        child=serializers.ChoiceField(choices=COLUMN_ROLES),
        required=False,
        help_text="Column id to what it becomes: exactly one request (the "
        "caller's request), at most one expected outcome; account, persona and "
        "record columns are the row's starting facts; ignore leaves it out.",
    )
    conversation = serializers.UUIDField(
        required=False,
        help_text="Older shape: the conversation column (chat messages as JSON, "
        'lines that start "User:" or "Agent:", or plain text).',
    )
    labels = serializers.ListField(
        child=serializers.UUIDField(),
        max_length=MAX_LABEL_COLUMNS,
        required=False,
        default=list,
        help_text="Older shape: columns read as the row's labels.",
    )
    expected = serializers.UUIDField(
        allow_null=True,
        required=False,
        default=None,
        help_text="Older shape: the column that says what should happen.",
    )

    def validate_roles(self, value):
        try:
            roles = {UUID(str(column)): role for column, role in value.items()}
        except ValueError:
            raise serializers.ValidationError("Each key is a column id.") from None
        used = [role for role in roles.values() if role != "ignore"]
        if used.count("request") != 1:
            raise serializers.ValidationError(
                "Set one column to Caller's request: it's what each scenario's "
                "caller asks for."
            )
        if used.count("expected") > 1:
            raise serializers.ValidationError(
                "Only one column can be the expected outcome."
            )
        return roles

    def validate(self, attrs):
        if "roles" in attrs:
            if "conversation" in attrs or attrs["labels"] or attrs["expected"]:
                raise serializers.ValidationError(
                    "Send roles, or the conversation, labels and expected columns, "
                    "not both."
                )
            return columns_from_roles(attrs["roles"])
        if "conversation" not in attrs:
            raise serializers.ValidationError(
                {"roles": ["Set one column to Caller's request."]}
            )
        picked = [attrs["conversation"], *attrs["labels"]]
        if attrs["expected"] is not None:
            picked.append(attrs["expected"])
        if len(set(picked)) != len(picked):
            raise serializers.ValidationError("Each column may be picked once.")
        return DatasetColumns(
            conversation=attrs["conversation"],
            labels=attrs["labels"],
            expected=attrs["expected"],
        )


class EvidenceSelectionSerializer(SelectionSerializer):
    """An Observe select-all: the grid's own filter, minus the rows unticked.
    Sessions resolve as trace_session; traces and calls as trace, calls with
    is_voice_call."""


class EvidenceTopicSerializer(TopicSourceSerializer):
    """The Insights topic an import's sources were picked from."""

    source_ids = serializers.ListField(
        child=serializers.UUIDField(),
        max_length=MAX_IMPORT_SOURCES,
        required=False,
        help_text="Which of the import's sources are the topic's, where others "
        "were picked beside them. Leave out when all are.",
    )

    class Meta:
        # Its name in the contract from before it said which are the topic's.
        ref_name = "TopicSource"


class EvidenceErrorFeedPickSerializer(serializers.Serializer):
    """One situation or trace selected from an Error Feed issue."""

    cluster_id = serializers.CharField(max_length=128)
    source_id = serializers.CharField(max_length=320)
    unit = serializers.ChoiceField(
        choices=(
            EvidenceImport.SourceKind.SESSION,
            EvidenceImport.SourceKind.CALL,
            EvidenceImport.SourceKind.TRACE,
        ),
        default=EvidenceImport.SourceKind.TRACE,
    )


class EvidenceImportCreateSerializer(serializers.Serializer):
    """An Observe import (session, call or trace) names its project and either
    its ids or a select-all ``selection``; a dataset import its dataset, row ids
    and columns; a transcript import carries its transcripts; an Error Feed
    import names its project and picked issue situations; a failing-case import
    names its run and failing scenario keys."""

    OBSERVE = (
        EvidenceImport.SourceKind.SESSION,
        EvidenceImport.SourceKind.CALL,
        EvidenceImport.SourceKind.TRACE,
    )
    # What each kind needs and may take; any other source field is refused.
    NEEDS = {
        EvidenceImport.SourceKind.SESSION: ("project_id",),
        EvidenceImport.SourceKind.CALL: ("project_id",),
        EvidenceImport.SourceKind.TRACE: ("project_id",),
        EvidenceImport.SourceKind.TRANSCRIPT: ("transcripts",),
        EvidenceImport.SourceKind.DATASET: ("dataset_id", "columns"),
        EvidenceImport.SourceKind.ERROR_FEED: ("project_id", "picks"),
        EvidenceImport.SourceKind.FAILING_CASE: ("run_id", "scenario_keys"),
    }
    TAKES = {
        EvidenceImport.SourceKind.SESSION: ("ids", "selection", "topic", "goal"),
        EvidenceImport.SourceKind.CALL: ("ids", "selection", "topic", "goal"),
        EvidenceImport.SourceKind.TRACE: ("ids", "selection", "topic", "goal"),
        EvidenceImport.SourceKind.TRANSCRIPT: ("production", "goal"),
        EvidenceImport.SourceKind.DATASET: ("ids", "selected_all_rows", "production"),
        EvidenceImport.SourceKind.ERROR_FEED: ("reproduce",),
        EvidenceImport.SourceKind.FAILING_CASE: ("variations_per_case", "reproduce"),
    }
    SOURCE_FIELDS = (
        "project_id",
        "ids",
        "selection",
        "topic",
        "transcripts",
        "production",
        "dataset_id",
        "selected_all_rows",
        "columns",
        "goal",
        "picks",
        "run_id",
        "scenario_keys",
        "variations_per_case",
        "reproduce",
    )
    # The resolver each Observe kind selects through (model_hub bulk_selection).
    SELECTION_SOURCE = {
        EvidenceImport.SourceKind.SESSION: "trace_session",
        EvidenceImport.SourceKind.TRACE: "trace",
        EvidenceImport.SourceKind.CALL: "trace",
    }

    source_kind = serializers.ChoiceField(choices=EvidenceImport.SourceKind.choices)
    project_id = serializers.UUIDField(
        required=False,
        help_text="Session, call and trace imports: the Observe project.",
    )
    ids = serializers.ListField(
        child=serializers.UUIDField(),
        max_length=MAX_IMPORT_SOURCES,
        required=False,
        help_text="Session, call and trace imports: session ids, or the trace ids "
        "of calls or traces, in the order picked. Dataset imports: row ids, or "
        "with selected_all_rows the rows left out.",
    )
    selection = EvidenceSelectionSerializer(
        required=False,
        help_text="Session, call and trace imports, instead of ids: every source "
        "the filter matches, minus exclude_ids.",
    )
    topic = EvidenceTopicSerializer(
        required=False,
        help_text="Session, call and trace imports: the Insights topic the sources "
        "were picked from, so its page finds the tests they become.",
    )
    dataset_id = serializers.UUIDField(
        required=False, help_text="Dataset imports: the dataset."
    )
    selected_all_rows = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Dataset imports: every row of the dataset, except ids.",
    )
    columns = EvidenceDatasetColumnsSerializer(
        required=False, help_text="Dataset imports: the columns to read."
    )
    transcripts = serializers.ListField(
        child=EvidenceTranscriptInputSerializer(),
        min_length=1,
        max_length=MAX_SOURCES,
        required=False,
        help_text="Transcript imports: one case each, in this order.",
    )
    production = serializers.BooleanField(
        required=False,
        help_text="Transcript and dataset imports: the person says they come from "
        "production. Unsaid, they are not called production evidence.",
    )
    # Error Feed imports: situations or traces picked across issues.
    picks = EvidenceErrorFeedPickSerializer(many=True, required=False)
    # Failing-case imports: the completed run's test execution id.
    run_id = serializers.UUIDField(required=False)
    # Failing-case imports: failing or flaky scenario keys to generate variations from.
    scenario_keys = serializers.ListField(
        child=serializers.CharField(max_length=255),
        min_length=1,
        max_length=MAX_IMPORT_SOURCES,
        required=False,
    )
    # Failing-case imports: generated variations per failing case (default 3).
    variations_per_case = serializers.IntegerField(
        min_value=1,
        max_value=5,
        required=False,
        default=3,
    )
    # Error Feed and failing-case imports: run a private reproduce check
    # on the current agent version once drafting finishes.
    reproduce = serializers.BooleanField(required=False, default=True)
    goal = serializers.ChoiceField(
        choices=EvidenceImport.Goal.choices,
        required=False,
        default=EvidenceImport.Goal.REPRODUCE,
        help_text="What the drafts become. variants drafts two generated "
        "variants of each source. Dataset rows are requests, not recordings: "
        "each becomes one scenario, so a dataset import takes no goal.",
    )
    starting_data = serializers.ChoiceField(
        choices=EvidenceImport.StartingData.choices,
        default=EvidenceImport.StartingData.SYNTHETIC,
        help_text="For a case whose record holds no starting state: synthetic "
        "makes it up and labels it; conversation drafts a conversation-only "
        "test; blocked keeps the case blocked, with no builder turn.",
    )
    suite = serializers.CharField(
        max_length=SUITE_CHARS,
        allow_blank=True,
        required=False,
        default="",
        help_text="The named suite the added scenarios join; blank for none.",
    )
    tags = serializers.ListField(
        child=serializers.CharField(max_length=TAG_CHARS),
        max_length=MAX_TAGS,
        required=False,
        default=list,
    )

    def validate_ids(self, value):
        if len(set(value)) != len(value):
            raise serializers.ValidationError("Each id may appear once.")
        return value

    def validate_tags(self, value):
        tags = [tag.strip() for tag in value if tag.strip()]
        return list(dict.fromkeys(tags))

    def validate(self, attrs):
        kind = attrs["source_kind"]
        needed = self.NEEDS[kind]
        allowed = {*needed, *self.TAKES.get(kind, ())}
        refused = [
            field
            for field in self.SOURCE_FIELDS
            if field not in allowed and field in self.initial_data
        ]
        errors = {
            **{
                field: [f"A {kind} import needs it."]
                for field in needed
                if field not in attrs
            },
            **{field: [f"A {kind} import does not take it."] for field in refused},
        }
        if kind in self.OBSERVE:
            errors.update(self._observe_errors(attrs))
        elif kind == EvidenceImport.SourceKind.DATASET:
            if not attrs.get("selected_all_rows") and not attrs.get("ids"):
                errors["ids"] = ["Pick at least one row."]
        elif kind == EvidenceImport.SourceKind.ERROR_FEED:
            if not attrs.get("picks"):
                errors["picks"] = ["Pick at least one situation or trace."]
        elif kind == EvidenceImport.SourceKind.FAILING_CASE:
            if not attrs.get("scenario_keys"):
                errors["scenario_keys"] = ["Pick at least one failing case."]
        if errors:
            raise serializers.ValidationError(errors)
        return attrs

    def _observe_errors(self, attrs) -> dict:
        kind = attrs["source_kind"]
        ids, selection = attrs.get("ids"), attrs.get("selection")
        if (ids is None) == (selection is None):
            return {"ids": ["Send ids or selection, not both."]}
        if ids is not None:
            return {} if ids else {"ids": ["Pick at least one."]}
        errors = []
        if selection["project_id"] != attrs.get("project_id"):
            errors.append("Its project_id must be the import's.")
        if selection["source_type"] != self.SELECTION_SOURCE[kind]:
            errors.append(
                f"A {kind} import selects {self.SELECTION_SOURCE[kind]} sources."
            )
        if selection["is_voice_call"] != (kind == EvidenceImport.SourceKind.CALL):
            errors.append("is_voice_call is true for calls only.")
        return {"selection": errors} if errors else {}


class EvidencePartSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=PART_STATUSES)
    reason = serializers.CharField(allow_blank=True)


class EvidenceTurnSerializer(serializers.Serializer):
    role = serializers.ChoiceField(choices=("user", "agent"))
    text = serializers.CharField(allow_blank=True)
    truncated = serializers.BooleanField()
    trace_id = serializers.CharField(
        allow_blank=True, help_text="Blank for a turn no trace recorded."
    )
    at = serializers.DateTimeField(allow_null=True)


class EvidenceTranscriptSerializer(EvidencePartSerializer):
    turns = EvidenceTurnSerializer(many=True)


class EvidenceToolCallSerializer(serializers.Serializer):
    span_id = serializers.CharField()
    trace_id = serializers.CharField()
    name = serializers.CharField(allow_blank=True)
    at = serializers.DateTimeField()
    failed = serializers.BooleanField()
    error = serializers.CharField(allow_blank=True)
    input = serializers.CharField(allow_blank=True)
    output = serializers.CharField(allow_blank=True)
    input_truncated = serializers.BooleanField()
    output_truncated = serializers.BooleanField()


class EvidenceToolCallsSerializer(EvidencePartSerializer):
    calls = EvidenceToolCallSerializer(many=True)


class EvidenceLabelSerializer(serializers.Serializer):
    name = serializers.CharField()
    kind = serializers.CharField()
    # As the annotator recorded it (a score, a text, a choice list): input
    # evidence, not a verdict.
    value = JsonValueField(allow_null=True)
    notes = serializers.CharField(allow_blank=True)
    target = serializers.ChoiceField(
        choices=("session", "trace", "span", "row"),
        help_text="row: a dataset row's label column.",
    )


class EvidenceLabelsSerializer(EvidencePartSerializer):
    labels = EvidenceLabelSerializer(many=True)


class EvidenceExpectedOutcomeSerializer(EvidencePartSerializer):
    text = serializers.CharField(allow_blank=True)


class EvidenceNewCheckSerializer(serializers.Serializer):
    name = serializers.CharField()
    what = serializers.CharField(allow_blank=True)


class EvidenceDuplicateOfSerializer(serializers.Serializer):
    import_id = serializers.UUIDField(help_text="The import holding the case.")
    case_id = serializers.UUIDField()
    scenario_name = serializers.CharField(
        allow_blank=True, help_text="Its drafted scenario's title; blank until drafted."
    )


class EvidenceImportCaseSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    source_id = serializers.CharField()
    name = serializers.CharField(
        allow_blank=True,
        help_text="A transcript's name as the person gave it, redacted; a dataset "
        "row's place in the import and its dataset ('Row 2 · Support evals'); "
        "blank for an Observe source.",
    )
    status = serializers.ChoiceField(choices=EvidenceImportCase.Status.choices)
    reason = serializers.CharField(allow_blank=True)
    simulated = serializers.BooleanField(
        required=False,
        default=False,
        help_text="True when this case came from a simulated conversation rather "
        "than production traffic.",
    )
    source_available = serializers.BooleanField(
        help_text="False once Observe or the dataset no longer holds the source: "
        "its provenance is unavailable, though what became of the case stands. "
        "Always true for a transcript, whose text is stored."
    )
    scenario_key = serializers.CharField(
        allow_blank=True, help_text="The drafted scenario's key, once drafted."
    )
    scenario_name = serializers.CharField(
        allow_blank=True,
        help_text="The drafted scenario's title, once drafted; blank when the "
        "builder gave none.",
    )
    new_checks = EvidenceNewCheckSerializer(
        many=True,
        help_text="Checks this case adds to the environment when it is added: each "
        "one is new, never a change to an existing check.",
    )
    changed_since_import = serializers.BooleanField(
        allow_null=True,
        help_text="Null when unknown: the source is gone, or part of it could not "
        "be read now or when the import was made. Always null for a transcript, "
        "which has no source to read again.",
    )
    also_from = serializers.IntegerField(
        min_value=0,
        help_text="How many more sources hold this case: the same source or the "
        "same conversation imported again, in this import or a later one.",
    )
    duplicate_of = EvidenceDuplicateOfSerializer(
        allow_null=True,
        help_text="For a case already imported (status duplicate): the case of "
        "another import it repeats, proposed there. Null otherwise, or once that "
        "case is gone.",
    )
    trace_ids = serializers.ListField(child=serializers.CharField())
    started_at = serializers.DateTimeField(allow_null=True)
    ended_at = serializers.DateTimeField(allow_null=True)
    transcript = EvidenceTranscriptSerializer()
    tool_calls = EvidenceToolCallsSerializer()
    tool_inputs = EvidencePartSerializer(
        help_text="Whether the tool calls recorded their inputs."
    )
    tool_outputs = EvidencePartSerializer(
        help_text="Whether the tool calls recorded their outputs."
    )
    starting_state = EvidencePartSerializer(
        help_text="The records the agent's tools read before the conversation."
    )
    labels = EvidenceLabelsSerializer()
    expected_outcome = EvidenceExpectedOutcomeSerializer(
        help_text="What a dataset row's expected outcome column says should happen."
    )


class EvidenceRedactionFindingSerializer(serializers.Serializer):
    case_id = serializers.UUIDField()
    part = serializers.ChoiceField(
        choices=("transcript", "tool_calls", "labels", "expected_outcome")
    )
    index = serializers.IntegerField(min_value=0)
    field = serializers.ChoiceField(
        choices=("text", "input", "output", "error", "notes", "value", "name")
    )
    entity = serializers.CharField()
    start = serializers.IntegerField(min_value=0)
    end = serializers.IntegerField(min_value=0)
    value = serializers.CharField()
    replacement = serializers.CharField()


class EvidenceRedactionSerializer(serializers.Serializer):
    method = serializers.ChoiceField(
        choices=("presidio", "basic"),
        help_text="basic: a fixed-shape match, for a server without Presidio; it "
        "finds no names or addresses.",
    )
    reason = serializers.CharField(allow_blank=True)
    findings = EvidenceRedactionFindingSerializer(many=True)
    total = serializers.IntegerField(
        min_value=0, help_text="Every finding, including those past the listed ones."
    )


class EvidenceImportSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    environment_id = serializers.UUIDField()
    project_id = serializers.UUIDField(
        allow_null=True,
        help_text="The Observe project; null for evidence from outside Observe.",
    )
    dataset_id = serializers.UUIDField(
        allow_null=True, help_text="A dataset import's dataset; null otherwise."
    )
    agent_version_id = serializers.UUIDField(allow_null=True)
    source_kind = serializers.ChoiceField(choices=EvidenceImport.SourceKind.choices)
    created_at = serializers.DateTimeField()
    simulated = serializers.BooleanField(
        help_text="True when the sources come from a Simulator project: simulated "
        "conversations, not production evidence."
    )
    production = serializers.BooleanField(
        help_text="True for production evidence: an Observe project that is not a "
        "Simulator project, or transcripts or dataset rows the person said come "
        "from production."
    )
    drafting = serializers.BooleanField(
        help_text="True while the environment's builder is drafting cases."
    )
    cases = EvidenceImportCaseSerializer(many=True)
    redaction = EvidenceRedactionSerializer()


class EvidenceImportListItemSerializer(serializers.Serializer):
    """One import of an environment a person can still finish."""

    id = serializers.UUIDField()
    source_kind = serializers.ChoiceField(choices=EvidenceImport.SourceKind.choices)
    source_name = serializers.CharField(
        allow_null=True,
        help_text="The Observe project's or dataset's name; a transcript import's "
        "first transcript name, or null when it has none.",
    )
    source_available = serializers.BooleanField(
        help_text="False once the Observe project or dataset was deleted."
    )
    case_count = serializers.IntegerField(min_value=0)
    added_count = serializers.IntegerField(
        min_value=0, help_text="Cases already added to the suite."
    )
    drafted_count = serializers.IntegerField(
        min_value=0, help_text="Cases drafted and waiting for review."
    )
    queued_count = serializers.IntegerField(
        min_value=0,
        help_text="Cases waiting for their batch or in the batch drafting now.",
    )
    status = serializers.ChoiceField(
        choices=("waiting", "drafting", "drafted", "partly_added", "blocked"),
        help_text="drafting: the builder is drafting its cases now. partly_added: "
        "some cases were added and some can still be. blocked: only blocked cases "
        "are left, to retry by importing again or to discard.",
    )
    created_at = serializers.DateTimeField()
    can_discard = serializers.BooleanField(
        help_text="False while the builder drafts its cases. Discarding an import "
        "with added cases discards only the cases not added."
    )


class EvidenceDraftRefSerializer(serializers.Serializer):
    id = serializers.UUIDField(allow_null=True)
    revision = serializers.IntegerField(min_value=0)


class EvidenceExpectedDraftsSerializer(serializers.Serializer):
    environment = EvidenceDraftRefSerializer()
    suite = EvidenceDraftRefSerializer()


class EvidenceImportAddSerializer(serializers.Serializer):
    case_ids = serializers.ListField(
        child=serializers.UUIDField(), min_length=1, max_length=MAX_IMPORT_CASES
    )
    expected_drafts = EvidenceExpectedDraftsSerializer(
        help_text="The unsaved changes the review saw (GET drafts); none means the "
        "suite is saved with the cases."
    )
    idempotency_key = serializers.CharField(max_length=128)


class EvidenceImportAddResponseSerializer(serializers.Serializer):
    saved = serializers.BooleanField(
        help_text="True: the suite was saved with the cases. False: they joined the "
        "unsaved changes beside other edits."
    )
    evidence_import = EvidenceImportSerializer()


class EvidenceImportDraftSerializer(serializers.Serializer):
    case_ids = serializers.ListField(
        child=serializers.UUIDField(),
        max_length=MAX_IMPORT_CASES,
        required=False,
        default=list,
        help_text="The import's waiting cases the environment's builder drafts, "
        f"{DRAFT_BATCH} at a time.",
    )
    all_pending = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Every waiting case of the import, instead of case_ids.",
    )
    shows = serializers.DictField(
        child=serializers.ChoiceField(choices=SHOWS),
        required=False,
        default=dict,
        help_text="What the person says each case records, by case id; the "
        "import's goal says it for the rest.",
    )

    def validate(self, attrs):
        if attrs["all_pending"] == bool(attrs["case_ids"]):
            raise serializers.ValidationError(
                "Send case_ids, or all_pending, not both."
            )
        return attrs


class EvidenceCaseIdsSerializer(serializers.Serializer):
    case_ids = serializers.ListField(
        child=serializers.UUIDField(), min_length=1, max_length=MAX_IMPORT_CASES
    )

    def validate_case_ids(self, value):
        return list(dict.fromkeys(value))


class EvidenceImportRefusalSerializer(serializers.Serializer):
    """A refused change to an import's cases; nothing of the request was applied."""

    error = serializers.CharField(
        help_text=(
            "case_copy_promoted: a rejection made another import's copy of a case"
            " the one to draft, so it can't be undone; evidence_case_not_reviewable:"
            " a case changed since it was read."
        )
    )
    message = serializers.CharField()
    retryable = serializers.BooleanField()


class EvidenceImportRejectSerializer(EvidenceCaseIdsSerializer):
    reason = serializers.CharField(
        min_length=1,
        max_length=REJECT_REASON_CHARS,
        help_text="Why the person rejects the drafts; kept on each case.",
    )


class EvidenceImportMergeSerializer(EvidenceCaseIdsSerializer):
    keep = serializers.UUIDField(
        help_text="The drafted case that stays; the others merge into it."
    )

    def validate(self, attrs):
        if len(attrs["case_ids"]) < 2:
            raise serializers.ValidationError(
                {"case_ids": ["Merge at least two drafts."]}
            )
        if attrs["keep"] not in attrs["case_ids"]:
            raise serializers.ValidationError({"keep": ["Keep one of case_ids."]})
        return attrs


class EvidenceImportRunEpochSerializer(AgentFixIssueRunSerializer):
    """Run Epoch from an import's review: the drafted cases kept, and the launch
    form's settings, as Run Epoch from an Error Feed issue takes them."""

    case_ids = serializers.ListField(
        child=serializers.UUIDField(),
        min_length=1,
        max_length=MAX_IMPORT_CASES,
        help_text="The import's drafted cases to keep; every other case of the "
        "import is discarded.",
    )


class EvidenceProgressSerializer(serializers.Serializer):
    """Counts of the import's cases (variants each count), and its batches."""

    total = serializers.IntegerField(min_value=0)
    pending = serializers.IntegerField(min_value=0)
    queued = serializers.IntegerField(min_value=0, help_text="Waiting for their batch.")
    drafting = serializers.IntegerField(
        min_value=0, help_text="In the batch the builder drafts now."
    )
    drafted = serializers.IntegerField(min_value=0)
    blocked = serializers.IntegerField(min_value=0)
    rejected = serializers.IntegerField(min_value=0)
    merged = serializers.IntegerField(min_value=0)
    added = serializers.IntegerField(min_value=0)
    batch_size = serializers.IntegerField(min_value=1)
    batches_done = serializers.IntegerField(
        min_value=0, help_text="Batches settled since drafting last started."
    )
    batches_total = serializers.IntegerField(
        min_value=0,
        help_text="batches_done plus the batches the queued and drafting cases "
        "still need.",
    )
    stopped = serializers.BooleanField(
        help_text="Stop was asked: no further batch starts."
    )
    stopped_reason = serializers.ChoiceField(
        choices=EvidenceImport.StopReason.choices,
        allow_null=True,
        help_text="Why drafting stopped: user (Stop pressed) or usage_limit (the"
        " organization's usage refused the next batch). Null while not stopped.",
    )
    stopped_message = serializers.CharField(
        allow_blank=True,
        help_text="What the drafting view says about the stop, in plain words;"
        " blank while not stopped.",
    )


class EvidenceEpochSerializer(serializers.Serializer):
    """Run Epoch from this import, once asked."""

    state = serializers.ChoiceField(choices=("measuring", "launched", "ended"))
    job_id = serializers.UUIDField()
    baseline_run_id = serializers.UUIDField(
        allow_null=True,
        help_text="The baseline run's page id (its test execution); null until "
        "the run has one.",
    )
    baseline_run_test_id = serializers.UUIDField(
        allow_null=True, help_text="The baseline run's test, for its page's path."
    )
    fix_run_id = serializers.UUIDField(allow_null=True)
    ending = AgentFixFailureSerializer(
        allow_null=True, help_text="Why it ended before the epoch started."
    )


class EvidenceSourceRefSerializer(serializers.Serializer):
    case_id = serializers.UUIDField()
    source_id = serializers.CharField()
    source_ref = serializers.CharField(allow_blank=True)


class EvidenceSourceIssueSerializer(serializers.Serializer):
    cluster_id = serializers.CharField()
    project_id = serializers.UUIDField()
    title = serializers.CharField(allow_blank=True)


class CaseReproductionSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=get_args(ReproductionStatus))
    trials = serializers.IntegerField(min_value=0)
    passed = serializers.IntegerField(min_value=0)
    failed = serializers.IntegerField(min_value=0)
    errored = serializers.IntegerField(min_value=0)
    run_id = serializers.UUIDField(allow_null=True, required=False)
    completed_at = serializers.DateTimeField(allow_null=True, required=False)


class EvidenceReproduceProgressSerializer(serializers.Serializer):
    total = serializers.IntegerField(min_value=0)
    done = serializers.IntegerField(min_value=0)
    reproduced = serializers.IntegerField(min_value=0)
    not_reproduced = serializers.IntegerField(min_value=0)
    inconclusive = serializers.IntegerField(min_value=0)
    failed = serializers.IntegerField(min_value=0)


class EvidenceReviewCaseSerializer(serializers.Serializer):
    """One case as the review lists it, read from the database only."""

    id = serializers.UUIDField()
    source_id = serializers.CharField()
    source_ref = serializers.CharField(
        allow_blank=True,
        help_text="What a person knows the source by: a transcript's own id or "
        "its name. Blank for Observe and dataset sources, whose source_id is "
        "their real id.",
    )
    source_unit = serializers.CharField(allow_blank=True, required=False)
    source_issue = EvidenceSourceIssueSerializer(allow_null=True, required=False)
    source_run_id = serializers.UUIDField(allow_null=True, required=False)
    source_scenario_key = serializers.CharField(allow_blank=True, required=False)
    reproduction = CaseReproductionSerializer(allow_null=True, required=False)
    name = serializers.CharField(
        allow_blank=True,
        help_text="A transcript's name, or a dataset row's dataset; blank for "
        "an Observe source.",
    )
    status = serializers.ChoiceField(choices=EvidenceImportCase.Status.choices)
    reason_code = serializers.ChoiceField(
        choices=EvidenceImportCase.ReasonCode.choices,
        allow_blank=True,
        help_text="Why a case is blocked, as a code; the builder's own text is "
        "never sent.",
    )
    # A rejected case's reason, as the person gave it.
    reason = serializers.CharField(allow_blank=True)
    scenario_name = serializers.CharField(allow_blank=True)
    shows = serializers.ChoiceField(
        choices=EvidenceImportCase.Shows.choices, allow_blank=True
    )
    # 0 for the source; 1 and 2 for generated variants.
    variant = serializers.IntegerField(min_value=0)
    variant_of = serializers.UUIDField(allow_null=True)
    merged_into = serializers.UUIDField(allow_null=True)
    # Its own source, then the sources merged into it.
    sources = EvidenceSourceRefSerializer(many=True)


class EvidenceImportReviewSerializer(serializers.Serializer):
    """An import as the two-pane review and the drafting progress read it,
    polled while it drafts: from the database only, with no source read and
    nothing redacted."""

    id = serializers.UUIDField()
    source_kind = serializers.ChoiceField(choices=EvidenceImport.SourceKind.choices)
    source_name = serializers.CharField(
        allow_null=True,
        help_text="The Observe project's or dataset's name; a transcript "
        "import's first transcript name, or null.",
    )
    project_id = serializers.UUIDField(allow_null=True)
    dataset_id = serializers.UUIDField(allow_null=True)
    created_at = serializers.DateTimeField()
    production = serializers.BooleanField()
    simulated = serializers.BooleanField()
    drafting = serializers.BooleanField(
        help_text="True while a batch drafts or more wait for theirs."
    )
    # True while private reproduce check runs are in progress.
    reproducing = serializers.BooleanField(required=False, default=False)
    reproduce_trials = serializers.IntegerField(min_value=0, required=False, default=0)
    reproduce_progress = EvidenceReproduceProgressSerializer(required=False)
    goal = serializers.ChoiceField(choices=EvidenceImport.Goal.choices)
    starting_data = serializers.ChoiceField(choices=EvidenceImport.StartingData.choices)
    suite = serializers.CharField(allow_blank=True)
    tags = serializers.ListField(child=serializers.CharField())
    progress = EvidenceProgressSerializer()
    epoch_blocker = AgentFixFailureSerializer(
        allow_null=True,
        help_text="Why Run Epoch cannot start now, with what to do; null when it can.",
    )
    epoch_defaults = AgentFixIssueDefaultsSerializer()
    epoch = EvidenceEpochSerializer(allow_null=True)
    cases = EvidenceReviewCaseSerializer(many=True)


class EvidenceDraftCheckSerializer(serializers.Serializer):
    name = serializers.CharField()
    what = serializers.CharField(allow_blank=True)
    critical = serializers.BooleanField()
    new = serializers.BooleanField(
        help_text="Added to the environment's checks when the draft is added."
    )


class EvidenceDraftActorActionSerializer(
    HarnessEnvironmentScenarioActorActionSerializer
):
    class Meta:
        # The scenario rows publish the resolved action under the plain name.
        ref_name = "EvidenceDraftActorAction"


class EvidenceDraftActorSerializer(HarnessEnvironmentScenarioCallActorSerializer):
    """An actor the drafted scenario includes, as a run reads it."""

    class Meta:
        # The scenario rows publish the resolved actor under the plain name.
        ref_name = "EvidenceDraftActor"

    actions = EvidenceDraftActorActionSerializer(many=True, required=False)


class EvidenceDraftSerializer(serializers.Serializer):
    """The drafted scenario, as its scenario.json holds it."""

    name = serializers.CharField(allow_blank=True)
    instruction = serializers.CharField(allow_blank=True)
    tests = serializers.CharField(allow_blank=True)
    use_case = serializers.CharField(allow_blank=True)
    fixture = JsonValueField(allow_null=True)
    sub_goals = EvidenceDraftCheckSerializer(many=True)
    actors = EvidenceDraftActorSerializer(
        many=True, help_text="The scenario's actors, as a run reads them."
    )
    door_problem = JsonValueField(allow_null=True)


class EvidenceDraftNotesSerializer(serializers.Serializer):
    happened = serializers.CharField(allow_blank=True)
    assumptions = serializers.ListField(child=serializers.CharField())


class EvidenceRedactionCountSerializer(serializers.Serializer):
    entity = serializers.ChoiceField(choices=get_args(RedactedEntity))
    count = serializers.IntegerField(min_value=0)
    replacement = serializers.CharField(
        allow_blank=True, help_text="One replacement, never the value it replaced."
    )


class EvidenceToolSerializer(serializers.Serializer):
    name = serializers.CharField()
    in_world = serializers.BooleanField(
        help_text="False for a tool only production has: the world has none."
    )


class EvidenceImportCaseDetailSerializer(EvidenceImportCaseSerializer):
    """One case of the review with its source read now, and its draft."""

    source_ref = serializers.CharField(allow_blank=True)
    source_unit = serializers.CharField(allow_blank=True, required=False)
    source_issue = EvidenceSourceIssueSerializer(allow_null=True, required=False)
    source_run_id = serializers.UUIDField(allow_null=True, required=False)
    source_scenario_key = serializers.CharField(allow_blank=True, required=False)
    reproduction = CaseReproductionSerializer(allow_null=True, required=False)
    reason_code = serializers.ChoiceField(
        choices=EvidenceImportCase.ReasonCode.choices, allow_blank=True
    )
    shows = serializers.ChoiceField(
        choices=EvidenceImportCase.Shows.choices, allow_blank=True
    )
    draft = EvidenceDraftSerializer(allow_null=True)
    notes = EvidenceDraftNotesSerializer(allow_null=True)
    evidence_class = serializers.ChoiceField(
        choices=("observed", "synthetic", "conversation"),
        help_text="observed: the starting state was recorded. synthetic: the "
        "starting records are made up and labelled. conversation: no starting "
        "state, so checks on records are unmeasured.",
    )
    redaction_counts = EvidenceRedactionCountSerializer(many=True)
    tools = EvidenceToolSerializer(many=True)


class EvidencePeekQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    kind = serializers.ChoiceField(
        choices=(
            EvidenceImport.SourceKind.SESSION,
            EvidenceImport.SourceKind.TRACE,
            EvidenceImport.SourceKind.CALL,
        )
    )
    id = serializers.CharField(max_length=64)


class EvidencePeekTurnSerializer(serializers.Serializer):
    role = serializers.ChoiceField(choices=("user", "agent"))
    text = serializers.CharField(allow_blank=True)


class EvidencePeekToolCallSerializer(serializers.Serializer):
    name = serializers.CharField(allow_blank=True)
    failed = serializers.BooleanField()


class EvidencePeekSerializer(serializers.Serializer):
    """One Observe source at a glance, redacted as an import redacts it."""

    turns = EvidencePeekTurnSerializer(many=True, help_text="The first turns.")
    turns_more = serializers.IntegerField(min_value=0)
    tool_calls = EvidencePeekToolCallSerializer(many=True)
    starting_state = serializers.ChoiceField(choices=("recorded", "not_recorded"))
    outcome = serializers.ChoiceField(choices=("failed", "passed", "unknown"))


class ErrorFeedIssuesQuerySerializer(serializers.Serializer):
    search = serializers.CharField(
        max_length=200, allow_blank=True, required=False, default=""
    )
    severity = serializers.ChoiceField(
        choices=("urgent", "high", "medium", "low"),
        required=False,
        allow_blank=True,
        default="",
    )
    status = serializers.ChoiceField(
        choices=("open", "resolved", "ignored", "all"),
        required=False,
        default="open",
    )
    limit = serializers.IntegerField(
        min_value=1, max_value=100, required=False, default=25
    )
    offset = serializers.IntegerField(min_value=0, required=False, default=0)


class ErrorFeedProjectRefSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()


class ErrorFeedIssueItemSerializer(serializers.Serializer):
    id = serializers.CharField(allow_blank=True)
    cluster_id = serializers.CharField()
    project_id = serializers.UUIDField()
    title = serializers.CharField(allow_blank=True)
    description = serializers.CharField(allow_blank=True)
    severity = serializers.CharField()
    status = serializers.CharField()
    error_count = serializers.IntegerField()
    unique_traces = serializers.IntegerField()
    sessions = serializers.IntegerField()
    first_seen = serializers.DateTimeField(allow_null=True)
    last_seen = serializers.DateTimeField(allow_null=True)
    modality = serializers.CharField()
    situations_count = serializers.IntegerField(min_value=0)
    added_count = serializers.IntegerField(min_value=0)
    drafted_count = serializers.IntegerField(min_value=0)
    reproduced_count = serializers.IntegerField(min_value=0)


class ErrorFeedIssuesResponseSerializer(serializers.Serializer):
    linked = serializers.BooleanField()
    project = ErrorFeedProjectRefSerializer(allow_null=True)
    total = serializers.IntegerField(min_value=0)
    limit = serializers.IntegerField(min_value=1)
    offset = serializers.IntegerField(min_value=0)
    items = ErrorFeedIssueItemSerializer(many=True)


class ErrorFeedSituationsQuerySerializer(serializers.Serializer):
    cluster_id = serializers.CharField(max_length=128)


class ErrorFeedSituationSerializer(serializers.Serializer):
    id = serializers.CharField()
    source_id = serializers.CharField()
    unit = serializers.ChoiceField(choices=("session", "call", "trace"))
    trace_id = serializers.CharField()
    summary = serializers.CharField(allow_blank=True)
    reason = serializers.CharField()
    started_at = serializers.DateTimeField(allow_null=True)
    already_added = serializers.BooleanField()
    already_drafted = serializers.BooleanField()


class ErrorFeedSituationsResponseSerializer(serializers.Serializer):
    issue_id = serializers.UUIDField()
    cluster_id = serializers.CharField()
    title = serializers.CharField(allow_blank=True)
    description = serializers.CharField(allow_blank=True)
    severity = serializers.CharField()
    error_count = serializers.IntegerField()
    unique_traces = serializers.IntegerField()
    situations = ErrorFeedSituationSerializer(many=True)


class FailingCasesQuerySerializer(serializers.Serializer):
    run_id = serializers.UUIDField(required=False, allow_null=True)
    limit = serializers.IntegerField(
        min_value=1, max_value=50, required=False, default=20
    )


class FailingCaseCheckSerializer(serializers.Serializer):
    name = serializers.CharField()
    kind = serializers.ChoiceField(choices=("sub_goal", "evaluation"))
    reason = serializers.CharField(allow_blank=True)


class FailingCaseContextSerializer(serializers.Serializer):
    failed_checks = FailingCaseCheckSerializer(many=True)
    primary_failure_name = serializers.CharField(allow_blank=True)
    primary_failure_reason = serializers.CharField(allow_blank=True)
    quote = serializers.CharField(allow_blank=True)
    quote_role = serializers.CharField(allow_blank=True)
    quote_turn = serializers.IntegerField(allow_null=True)
    sample_call_id = serializers.UUIDField(allow_null=True)


class FailingCaseRunAgentVersionSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    version_number = serializers.IntegerField()


class FailingCaseRunSerializer(serializers.Serializer):
    test_execution_id = serializers.UUIDField()
    run_test_id = serializers.UUIDField()
    run_number = serializers.IntegerField(allow_null=True)
    status = serializers.CharField()
    agent_version = FailingCaseRunAgentVersionSerializer(allow_null=True)
    trials = serializers.IntegerField(min_value=1)
    total_scenarios = serializers.IntegerField(min_value=0)
    outcome_passed = serializers.IntegerField(min_value=0)
    outcome_failed = serializers.IntegerField(min_value=0)
    pass_rate = serializers.IntegerField(allow_null=True)
    started_at = serializers.DateTimeField(allow_null=True)
    completed_at = serializers.DateTimeField(allow_null=True)


class FailingCaseRowSerializer(serializers.Serializer):
    scenario = serializers.CharField()
    scenario_key = serializers.CharField()
    runs = serializers.IntegerField()
    evaluated = serializers.IntegerField()
    passed = serializers.IntegerField()
    failed = serializers.IntegerField()
    pass_rate = serializers.FloatField(allow_null=True)
    verdict = serializers.ChoiceField(
        choices=["passed", "failed", "flaky", "not_evaluated"]
    )
    call_ids = serializers.ListField(child=serializers.CharField())
    failure_context = FailingCaseContextSerializer()
    already_added = serializers.BooleanField()
    already_drafted = serializers.BooleanField()


class FailingCasesResponseSerializer(serializers.Serializer):
    runs = FailingCaseRunSerializer(many=True)
    selected_run_id = serializers.UUIDField(allow_null=True)
    cases = FailingCaseRowSerializer(many=True)


class ImportedSourcesQuerySerializer(serializers.Serializer):
    """Observe sources by ``project_id`` and ``ids``, or the rows of a dataset by
    ``dataset_id``: exactly one of the two."""

    project_id = serializers.UUIDField(
        required=False,
        help_text="Observe sources: the project the ids are of. Not with dataset_id.",
    )
    ids = serializers.CharField(
        allow_blank=True,
        required=False,
        help_text="Comma-separated Observe session, call, or trace IDs (max "
        f"{MAX_IMPORTED_IDS}). Not with dataset_id.",
    )
    dataset_id = serializers.UUIDField(
        required=False,
        help_text=f"Lists up to {MAX_IMPORTED_ROWS} rows from this dataset already "
        "added or drafted in this environment. As in the Observe picker, editing "
        "a row's cells leaves its badge in place and you can't select it again. "
        "A later import may still accept the edited row as new. "
        "Not with project_id or ids.",
    )

    def validate(self, attrs):
        observe = "project_id" in attrs or "ids" in attrs
        if observe and "dataset_id" in attrs:
            raise serializers.ValidationError(
                "Send project_id and ids, or dataset_id, not both."
            )
        if not observe and "dataset_id" not in attrs:
            raise serializers.ValidationError("Send project_id and ids, or dataset_id.")
        if observe and "project_id" not in attrs:
            raise serializers.ValidationError(
                {"project_id": ["Observe ids need their project."]}
            )
        return attrs


class ImportedSourcesResponseSerializer(serializers.Serializer):
    statuses = serializers.DictField(
        child=serializers.ChoiceField(choices=("added", "drafted")),
        help_text="Each Observe source id, or dataset row id, the environment "
        "already added or drafted. Ids only.",
    )
    truncated = serializers.BooleanField(
        help_text="More ids were asked, or more rows are added or drafted, than "
        "limit: the rest are left out."
    )
    limit = serializers.IntegerField(
        help_text=f"The most one answer covers: {MAX_IMPORTED_IDS} Observe ids "
        f"asked, or {MAX_IMPORTED_ROWS} dataset rows."
    )
