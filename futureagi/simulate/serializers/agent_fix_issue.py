"""The HTTP contract of Run Epoch from an Error Feed issue, for the issue page and the
`fi` CLI alike."""

from rest_framework import serializers

from simulate.pydantic_schemas.agent_fix import FixStep
from simulate.pydantic_schemas.agent_fix_issue import IssueJobPhase
from simulate.selectors.evidence_import import MAX_SOURCES
from simulate.serializers.agent_fix import (
    AgentFixFailureSerializer,
    AgentFixIssueDefaultsSerializer,
    AgentFixShipReadinessSerializer,
)
from simulate.serializers.evidence_import import EvidenceImportSerializer

_UNITS = ["call", "session", "trace"]
_REASONS = ["example", "cited", "recent"]
# Issues a status read takes at once: one page of the issue list.
STATUS_ISSUES_MAX = 100


class AgentFixIssueRefSerializer(serializers.Serializer):
    """An Error Feed issue as its URL names it: its id in its project."""

    cluster_id = serializers.CharField(max_length=20)
    project_id = serializers.UUIDField()


class AgentFixIssuePlanQuerySerializer(AgentFixIssueRefSerializer):
    # Left out, the environment the project's last Run Epoch from an issue used.
    environment_id = serializers.UUIDField(required=False)


class AgentFixIssueStatusQuerySerializer(serializers.Serializer):
    # Left out, the ids are read in every project the caller may read.
    project_id = serializers.UUIDField(required=False)
    cluster_ids = serializers.CharField(
        help_text="The issues' ids, comma-separated: one page of the issue list."
    )

    def validate_cluster_ids(self, value):
        ids = [one.strip() for one in value.split(",") if one.strip()]
        if not ids or len(ids) > STATUS_ISSUES_MAX:
            raise serializers.ValidationError(
                f"Name between 1 and {STATUS_ISSUES_MAX} issues."
            )
        return list(dict.fromkeys(ids))


class AgentFixIssueCreateSerializer(AgentFixIssueRefSerializer):
    environment_id = serializers.UUIDField()
    member_ids = serializers.ListField(
        child=serializers.CharField(max_length=64),
        min_length=1,
        max_length=MAX_SOURCES,
        help_text="The plan's picks after any swap: each pick's member_id.",
    )
    diagnosis_override = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        default=None,
        max_length=4000,
    )


class AgentFixIssueSamplePickSerializer(serializers.Serializer):
    member_id = serializers.CharField()
    unit = serializers.ChoiceField(choices=_UNITS)
    source_id = serializers.CharField()
    reason = serializers.ChoiceField(choices=_REASONS)
    started_at = serializers.CharField(allow_null=True)


class AgentFixIssueSampleSerializer(serializers.Serializer):
    unit = serializers.ChoiceField(choices=_UNITS, allow_null=True)
    picks = AgentFixIssueSamplePickSerializer(many=True)
    alternates = AgentFixIssueSamplePickSerializer(many=True)


class AgentFixIssueSerializer(serializers.Serializer):
    cluster_id = serializers.CharField()
    project_id = serializers.UUIDField()
    title = serializers.CharField(allow_null=True)


class AgentFixIssueEnvironmentSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()


class AgentFixIssueScenariosSerializer(serializers.Serializer):
    """The environment's scenarios from Error Feed issues, against its limit."""

    held = serializers.IntegerField()
    limit = serializers.IntegerField()


class AgentFixIssueLinkedAgentSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    source_kind = serializers.CharField(allow_blank=True)
    editable = serializers.BooleanField()


class AgentFixIssueDiagnosisSerializer(serializers.Serializer):
    description = serializers.CharField(allow_null=True)
    fix_hypothesis = serializers.CharField(allow_null=True)
    falsifier = serializers.CharField(allow_null=True)


class AgentFixIssueFitWarningSerializer(serializers.Serializer):
    code = serializers.CharField()
    message = serializers.CharField()


class AgentFixIssuePlanSerializer(serializers.Serializer):
    """What Run Epoch on an issue shows before anything is drafted. No model is called
    to make it."""

    issue = AgentFixIssueSerializer()
    environment = AgentFixIssueEnvironmentSerializer(allow_null=True)
    blocked = AgentFixFailureSerializer(
        allow_null=True,
        help_text="Why no epoch can be drafted now, with what to do. With no environment,"
        " environment_none (none of yours can run an Epoch) or environment_not_picked"
        " (pick one for the project).",
    )
    sample = AgentFixIssueSampleSerializer()
    # The issue's epoch in progress, to open instead of starting another.
    open_job_id = serializers.UUIDField(allow_null=True)
    issue_scenarios = AgentFixIssueScenariosSerializer(allow_null=True)
    defaults = AgentFixIssueDefaultsSerializer()
    # How the epoch's winner would ship; null with no environment, before its agent has
    # a version, and for an agent Epoch can't change.
    ship = AgentFixShipReadinessSerializer(allow_null=True)
    project_linked = serializers.BooleanField()
    linked_agent = AgentFixIssueLinkedAgentSerializer(allow_null=True)
    agent_editable = serializers.BooleanField()
    diagnosis = AgentFixIssueDiagnosisSerializer(allow_null=True)
    # The fix the issue's last root-cause analysis proposed, which starts the plan's
    # suggested change; null without one, and for an issue of sessions.
    rca_fix = serializers.CharField(allow_null=True)
    fit_warnings = AgentFixIssueFitWarningSerializer(many=True)


class AgentFixIssueBaselineSerializer(serializers.Serializer):
    # The run's test execution, as every run page names it.
    run_id = serializers.UUIDField(source="test_execution_id")
    state = serializers.CharField()
    scenarios = serializers.IntegerField()
    completed_count = serializers.IntegerField()
    failed_count = serializers.IntegerField()


class AgentFixIssueEpochSerializer(serializers.Serializer):
    """The job's newest epoch, as the issue shows it; its page says the rest."""

    id = serializers.UUIDField()
    number = serializers.IntegerField(allow_null=True)
    environment_id = serializers.UUIDField()
    state = serializers.CharField()
    step = serializers.ChoiceField(
        choices=[one.value for one in FixStep], allow_null=True
    )
    failure_code = serializers.CharField(allow_null=True)
    retryable = serializers.BooleanField()
    continuable = serializers.BooleanField()
    limited_validation = serializers.BooleanField()
    # The winner's pull request, once it was opened.
    pull_request_url = serializers.CharField(allow_null=True)


class AgentFixIssueJobSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    phase = serializers.ChoiceField(choices=[one.value for one in IssueJobPhase])
    # The issue as the feed shows it now; null once no live issue is left.
    issue = AgentFixIssueSerializer(allow_null=True)
    environment = AgentFixIssueEnvironmentSerializer()
    sample = AgentFixIssueSamplePickSerializer(many=True)
    # Why the job ended before an epoch started.
    ending = AgentFixFailureSerializer(allow_null=True)
    baseline = AgentFixIssueBaselineSerializer(allow_null=True)
    epoch = AgentFixIssueEpochSerializer(allow_null=True)
    created_at = serializers.DateTimeField()


class AgentFixIssueJobDetailSerializer(AgentFixIssueJobSerializer):
    # The drafts to review, as an environment's import review shows them.
    evidence_import = EvidenceImportSerializer()
    # What Run Epoch's form starts from, as the plan gave it.
    defaults = AgentFixIssueDefaultsSerializer()
    # Diagnosis override entered at plan or review; null when using stored diagnosis.
    diagnosis_override = serializers.CharField(allow_null=True)


class AgentFixIssueStatusSerializer(serializers.Serializer):
    cluster_id = serializers.CharField()
    project_id = serializers.UUIDField()
    job = AgentFixIssueJobSerializer()


class AgentFixIssueStatusListSerializer(serializers.Serializer):
    """Each named issue's newest job; an issue with none is left out."""

    results = AgentFixIssueStatusSerializer(many=True)
