import copy
import re
import uuid
from functools import partial
from typing import Any, Literal, cast

import structlog
from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import models, transaction
from django.db.models import Q
from pydantic import BaseModel, validator

from accounts.models.organization import Organization
from accounts.models.user import User
from model_hub.models.choices import (
    FeedbackSourceChoices,
    ModelChoices,
    OwnerChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Column, Dataset, KnowledgeBaseFile
from model_hub.models.eval_groups import (  # Commented out to avoid circular import
    EvalGroup,
)
from tfc.utils.base_model import BaseModel as ModelBaseModel
from tfc.utils.base_model import NoWorkspaceFilterManager

logger = structlog.get_logger(__name__)

# Evaluator type whose scores the caller (the SDK) computes and uploads as run
# score_refs. The server never executes it (SRV-5).
EXTERNAL_EVAL_TYPE = "external"
# Metric statuses that queue or mark a server-side execution.
EXECUTING_METRIC_STATUSES = frozenset(
    {
        StatusType.NOT_STARTED.value,
        StatusType.QUEUED.value,
        StatusType.RUNNING.value,
        StatusType.EXPERIMENT_EVALUATION.value,
        StatusType.OPTIMIZATION_EVALUATION.value,
    }
)


def validate_eval_name(value):
    cleaned_name = value.strip()

    if cleaned_name == "":
        raise DjangoValidationError("Name cannot be empty.")

    if not re.match(r"^[0-9a-z_-]+$", cleaned_name):
        raise DjangoValidationError(
            "Name can only contain lowercase alphabets, numbers, hyphens (-), or underscores (_)."
        )

    if (
        cleaned_name.startswith("-")
        or cleaned_name.startswith("_")
        or cleaned_name.endswith("-")
        or cleaned_name.endswith("_")
    ):
        raise DjangoValidationError(
            "Name cannot start or end with hyphens (-) or underscores (_)."
        )

    if "_-" in cleaned_name or "-_" in cleaned_name:
        raise DjangoValidationError(
            "Name cannot contain consecutive separators (_- or -_)."
        )

    return cleaned_name


class ConfigParam(BaseModel):
    type: str
    default: Any | None = None


class ConfigParamsDesc(BaseModel):
    text: str | None = None
    response: str | None = None
    rule_prompt: str | None = None
    choices: str | None = None
    input: str | None = None
    multi_choice: str | None = None
    output: str | None = None
    expected_response: str | None = None
    criteria: str | None = None
    context: str | None = None
    query: str | None = None
    actual_json: str | None = None
    expected_json: str | None = None
    code: str | None = None
    model: str | None = None
    prompt: str | None = None
    eval_prompt: str | None = None
    system_prompt: str | None = None
    grading_criteria: str | None = None


class EvalConfigModel(BaseModel):
    required_keys: list[str] | None = None
    optional_keys: list[str] | None = None
    output: Literal["Pass/Fail", "score", "reason", "choices", ""] | None = None
    eval_type_id: str | None = None
    config: dict[str, ConfigParam] | None = None
    config_params_desc: ConfigParamsDesc | None = None
    config_params_option: dict[str, list[str]] | None = None
    config_params_constraints: dict[str, str] | None = None

    class Config:
        extra = "forbid"  # Prevents additional fields from being included


class EvalTemplate(ModelBaseModel):
    """
    Template containing configurations and eval types for evaluation.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=2000)
    description = models.CharField(max_length=1000, blank=True, null=True, default="")
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="template_org",
        null=True,
        blank=True,
    )
    workspace = models.ForeignKey(
        "accounts.Workspace",
        on_delete=models.CASCADE,
        related_name="eval_templates",
        null=True,
        blank=True,
    )
    owner = models.CharField(
        max_length=50,
        choices=OwnerChoices.get_choices(),
        default=OwnerChoices.SYSTEM.value,
    )
    eval_tags = ArrayField(
        models.CharField(max_length=100),  # Specify the max length for each tag
        blank=True,  # Allows an empty list as a default
        default=list,  # Uses an empty list as the default value
    )
    config = models.JSONField(default=dict, blank=True)
    eval_id = models.IntegerField(default=0)
    criteria = models.CharField(max_length=100000, blank=True, default="", null=True)
    choices = models.JSONField(default=list, blank=True, null=True)
    multi_choice = models.BooleanField(default=False, null=True)
    model = models.CharField(max_length=255, null=True, blank=True)
    visible_ui = models.BooleanField(default=True)
    proxy_agi = models.BooleanField(default=True)
    evaluator_id = models.UUIDField(max_length=255, null=True, blank=True)

    # --- Template Type (Phase 7) ---
    template_type = models.CharField(
        max_length=20,
        default="single",
        help_text="single or composite",
    )

    # --- Eval Type ---
    eval_type = models.CharField(
        max_length=10,
        choices=[
            ("agent", "Agent"),
            ("llm", "LLM"),
            ("code", "Code"),
            (EXTERNAL_EVAL_TYPE, "External"),
            ("dag", "Decision tree"),
            ("remote", "Remote scorer"),
        ],
        default="llm",
        help_text=(
            "Evaluator type: agent (Falcon AI powered), llm (LLM-as-a-judge), "
            "code (custom code), dag (decision tree), external (scored by the "
            "caller, e.g. the SDK; never executed by the server)"
        ),
    )

    # --- Permissions ---
    allow_edit = models.BooleanField(
        default=True,
        help_text="Whether users can edit this eval template. False for system evals.",
    )
    allow_copy = models.BooleanField(
        default=True,
        help_text="Whether users can duplicate/copy this eval template.",
    )

    # --- Scoring Revamp Fields (Phase 2) ---
    class OutputTypeNormalized(models.TextChoices):
        PASS_FAIL = "pass_fail", "Pass/Fail"
        PERCENTAGE = "percentage", "Percentage"
        DETERMINISTIC = "deterministic", "Deterministic"

    output_type_normalized = models.CharField(
        max_length=20,
        choices=OutputTypeNormalized.choices,
        null=True,
        blank=True,
        help_text="Normalized output type: pass_fail, percentage, deterministic",
    )
    pass_threshold = models.FloatField(
        null=True,
        blank=True,
        default=0.5,
        help_text="Score >= threshold means pass. Range 0.0-1.0",
    )
    choice_scores = models.JSONField(
        null=True,
        blank=True,
        help_text='Maps choice labels to 0-1 scores: {"Yes": 1.0, "No": 0.0}',
    )

    # --- Error Localization (Phase 19) ---
    error_localizer_enabled = models.BooleanField(
        default=False,
        help_text="Enable error localization to pinpoint which input parts caused eval failures.",
    )

    # --- Composite Aggregation (Phase 7G) ---
    aggregation_enabled = models.BooleanField(
        default=True,
        help_text="Enable score aggregation for composite evals. When False, children run independently.",
    )
    aggregation_function = models.CharField(
        max_length=20,
        default="weighted_avg",
        choices=[
            ("weighted_avg", "Weighted Average"),
            ("avg", "Average"),
            ("min", "Minimum"),
            ("max", "Maximum"),
            ("pass_rate", "Pass Rate"),
        ],
        help_text="Aggregation function for composite eval scores.",
    )
    composite_child_axis = models.CharField(
        max_length=20,
        blank=True,
        default="",
        choices=[
            ("pass_fail", "Pass / Fail"),
            ("percentage", "Score"),
            ("choices", "Choices"),
            ("code", "Code"),
        ],
        help_text="For composite evals: which tab/axis children must belong to. Enforces homogeneity.",
    )

    def clean(self):
        super().clean()
        if self.owner == OwnerChoices.USER.value:
            validate_eval_name(self.name)
            if (
                EvalTemplate.objects.filter(
                    name=self.name, organization=self.organization, deleted=False
                )
                .exclude(id=self.id)
                .exists()
            ):
                raise DjangoValidationError(
                    f"Eval template with name {self.name} already exists for organization."
                )
            if (
                EvalTemplate.no_workspace_objects.filter(
                    name=self.name, owner=OwnerChoices.SYSTEM.value, deleted=False
                )
                .exclude(id=self.id)
                .exists()
            ):
                raise DjangoValidationError(
                    f"Eval template with name {self.name} already exists for system."
                )
        # try:
        #     EvalConfigModel(**self.config)
        # except ValidationError as e:
        #     raise DjangoValidationError(f"Invalid config format: {str(e)}")

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)


class UserEvalConfigModel(BaseModel):
    mapping: dict[str, str] | None = (
        None  # Allows any key names with UUID string values or None
    )
    config: dict[str, str] | None = None  # Allows any config parameters or None

    class Config:
        extra = "forbid"  # Prevents additional fields from being included

    @validator("mapping")
    def validate_mapping(cls, v):
        if v is not None and not isinstance(v, dict):
            raise ValueError("mapping must be a dictionary")
        return v

    @validator("config")
    def validate_config(cls, v):
        if v is not None and not isinstance(v, dict):
            raise ValueError("config must be a dictionary")
        return v


class UserEvalMetric(ModelBaseModel):
    @classmethod
    def get_metrics_using_column(
        cls, organization_id: str, column_id: str
    ) -> list["UserEvalMetric"]:
        """
        Returns a list of UserEvalMetric instances that use the specified column_id
        in their config mapping, regardless of the mapping key.

        Args:
            organization_id: The ID of the organization to filter metrics
            column_id: The UUID of the column to search for in config mappings

        Returns:
            List of UserEvalMetric instances that use the specified column
        """
        column = Column.objects.filter(
            id=column_id, dataset__organization_id=organization_id
        ).first()
        if column:
            metrics = cls.objects.filter(
                organization_id=organization_id,
                deleted=False,
                show_in_sidebar=True,
                dataset=column.dataset,
            )
        else:
            metrics = cls.objects.filter(
                organization_id=organization_id, deleted=False, show_in_sidebar=True
            )

        return [
            metric
            for metric in metrics
            if cls.config_uses_column(metric.config or {}, str(column_id))
        ]

    @staticmethod
    def config_uses_column(config: dict, column_id: str) -> bool:
        def check_value_in_dict(d: dict, search_value: str) -> bool:
            """Check whether nested config values reference a column id."""
            for value in d.values():
                if isinstance(value, str):
                    if search_value in value or f"{{{{{search_value}}}}}" in value:
                        return True
                elif isinstance(value, dict):
                    if check_value_in_dict(value, search_value):
                        return True
            return False

        return bool(
            config.get("mapping") and check_value_in_dict(config["mapping"], column_id)
        ) or bool(
            config.get("config") and check_value_in_dict(config["config"], column_id)
        )

    """
    Stores individual user-specific variable values required to run the metric.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=2000)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="user_template_org",
        null=True,
        blank=True,
    )
    workspace = models.ForeignKey(
        "accounts.Workspace",
        on_delete=models.CASCADE,
        related_name="user_eval_metrics",
        null=True,
        blank=True,
    )
    template = models.ForeignKey(
        EvalTemplate,
        on_delete=models.CASCADE,
        related_name="user_metrics",
        help_text="Link to the metric template configuration.",
    )
    dataset = models.ForeignKey(Dataset, on_delete=models.CASCADE)
    config = models.JSONField(default=dict, blank=True)
    status = models.CharField(
        max_length=100,
        default=StatusType.INACTIVE.value,
        choices=StatusType.get_choices(),
    )
    show_in_sidebar = models.BooleanField(default=True)
    source_id = models.CharField(max_length=255, null=True, blank=True, default="")
    column_deleted = models.BooleanField(default=False)
    error_localizer = models.BooleanField(default=False)
    kb_id = models.UUIDField(null=True, blank=True)
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="evaluation_user",
        null=True,
        blank=True,
        default=None,
    )
    model = models.CharField(
        max_length=255, null=True, blank=True, default=ModelChoices.TURING_LARGE.value
    )

    eval_group = models.ForeignKey(
        EvalGroup, on_delete=models.CASCADE, null=True, blank=True
    )

    # --- Composite Eval (Phase 7 wiring) ---
    composite_weight_overrides = models.JSONField(
        null=True,
        blank=True,
        default=None,
        help_text=(
            "Per-binding weight overrides for composite child evals. "
            'Maps {"<child_template_id>": <weight float>}. '
            "When null, runners fall back to CompositeEvalChild.weight on the template. "
            "Ignored for single evals."
        ),
    )

    pinned_version = models.ForeignKey(
        "model_hub.EvalTemplateVersion",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="pinned_user_metrics",
        help_text="Pin to a specific template version for runtime.",
    )

    # Dataset evals preselected in the dataset's new experiments ("Use in new
    # experiments"). Written only by model_hub.services.experiment_defaults.
    is_experiment_default = models.BooleanField(
        default=False,
        db_default=False,
        help_text="Preselect this dataset eval in the dataset's new experiments.",
    )

    def clean(self):
        super().clean()
        # An external metric is scored by the caller; refuse every save that
        # would queue or mark it as executing on the server (SRV-5).
        if (
            self.status in EXECUTING_METRIC_STATUSES
            and self.template_id
            and self._template_is_external()
        ):
            raise DjangoValidationError(
                {
                    "status": (
                        f"External metric {self.name!r} is scored by the caller "
                        "and is never executed by the server."
                    )
                }
            )
        # try:
        #     UserEvalConfigModel(**self.config)
        # except ValidationError as e:
        #     raise DjangoValidationError(f"Invalid config format: {str(e)}")

    def _template_is_external(self) -> bool:
        # Use the loaded template when it is the current one (EvaluationRunner
        # and the workers select_related it); query only when it is not.
        if UserEvalMetric.template.is_cached(self):
            template = self.template
            if template is not None and template.pk == self.template_id:
                return template.eval_type == EXTERNAL_EVAL_TYPE
        return EvalTemplate.all_objects.filter(
            id=self.template_id, eval_type=EXTERNAL_EVAL_TYPE
        ).exists()

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)


class Feedback(ModelBaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    source = models.CharField(
        max_length=50, choices=FeedbackSourceChoices.get_choices()
    )
    source_id = models.CharField(max_length=255)
    user_eval_metric = models.ForeignKey(
        UserEvalMetric, on_delete=models.CASCADE, null=True, blank=True
    )
    eval_template = models.ForeignKey(
        EvalTemplate, on_delete=models.CASCADE, null=True, blank=True
    )
    value = models.TextField()  # Store value as text, convert as needed
    explanation = models.TextField(blank=True, null=True)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    row_id = models.CharField(max_length=255, null=True, blank=True)
    action_type = models.CharField(max_length=255, null=True, blank=True)
    feedback_improvement = models.TextField(blank=True, null=True)
    custom_eval_config_id = models.UUIDField(null=True, blank=True)

    organization = models.ForeignKey(
        "accounts.Organization",
        on_delete=models.CASCADE,
        related_name="feedbacks",
        null=True,  # Nullable for migration compatibility
        blank=True,
    )
    workspace = models.ForeignKey(
        "accounts.Workspace",
        on_delete=models.CASCADE,
        related_name="feedbacks",
        null=True,  # Nullable (workspace is optional)
        blank=True,
    )

    class Meta:
        indexes = [
            models.Index(fields=["organization", "eval_template"]),
            models.Index(fields=["workspace", "eval_template"]),
        ]

    def clean(self):
        super().clean()

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, using=None, keep_parents=False):
        super().delete(using=using, keep_parents=keep_parents)
        transaction.on_commit(
            partial(tombstone_feedback_vectors, self.id),
            using=self._state.db,
        )


def tombstone_feedback_vectors(feedback_id):
    """Revoke few-shot retrieval eligibility for a Feedback record's vectors.

    Tombstones ClickHouse ``feedbacks`` rows carrying this record's identity.
    Best-effort — a CH outage must not block the Postgres delete.
    """
    try:
        from agentic_eval.core.database.ch_vector import ClickHouseVectorDB

        db_client = ClickHouseVectorDB()
        try:
            db_client.mark_deleted_by_metadata(
                "feedbacks",
                {"feedback_id": str(feedback_id)},
            )
        finally:
            db_client.close()
    except Exception:
        logger.exception(
            "feedback_vector_tombstone_failed", feedback_id=str(feedback_id)
        )


class EvalSettings(ModelBaseModel):
    eval_id = models.UUIDField(null=True, blank=True)
    column_config = ArrayField(
        models.JSONField(max_length=100), blank=True, default=list
    )
    source = models.CharField(max_length=50, blank=True)
    user = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True)

    class Meta:
        db_table = "eval_settings"
        unique_together = ("eval_id", "source", "user")


class Evaluator(ModelBaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    eval_template = models.ForeignKey(
        EvalTemplate, on_delete=models.CASCADE, related_name="evaluators"
    )
    name = models.CharField(max_length=2000, blank=True, null=True)
    description = models.TextField(blank=True, null=True)
    config = models.JSONField(default=dict, blank=True, null=True)
    source = models.CharField(max_length=100, null=True, blank=True, default="")
    error_localizer = models.BooleanField(default=False)
    kb = models.ForeignKey(
        KnowledgeBaseFile, on_delete=models.CASCADE, null=True, blank=True
    )
    eval_tags = ArrayField(
        models.CharField(max_length=100), blank=True, null=True, default=list
    )
    criteria = models.CharField(max_length=2000, blank=True, default="", null=True)
    choices = models.JSONField(default=list, blank=True, null=True)
    multi_choice = models.BooleanField(default=False, null=True)
    model = models.CharField(
        max_length=255, null=True, blank=True, default=ModelChoices.TURING_LARGE.value
    )
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="evaluator_user",
        null=True,
        blank=True,
        default=None,
    )


# =============================================================================
# Eval Template Versioning (Phase 5)
# =============================================================================


class ImmutableEvalVersionError(Exception):
    """A content field of a saved EvalTemplateVersion was asked to change."""


# Bookkeeping fields of an EvalTemplateVersion: the active-default flag, the
# soft-delete markers and the modification timestamp. Every other column is
# the version's content and never changes after the row is created; a content
# edit is a new version (``EvalTemplateVersion.objects.create_version``).
EVAL_VERSION_MUTABLE_FIELDS = frozenset(
    {"is_default", "deleted", "deleted_at", "updated_at"}
)


def _refuse_content_update(model, field_names):
    return None


class EvalTemplateVersionQuerySet(models.QuerySet):
    """Refuses bulk writes to a saved version's content fields."""

    def update(self, **kwargs):
        # Allow Django on_delete=SET_NULL cascades clearing created_by to None
        # when the authoring User or Organization is hard-deleted.
        checked = {
            k: v
            for k, v in kwargs.items()
            if not (k in {"created_by", "created_by_id"} and v is None)
        }
        _refuse_content_update(self.model, checked)
        return super().update(**kwargs)

    def bulk_update(self, objs, fields, batch_size=None):
        _refuse_content_update(self.model, fields)
        return super().bulk_update(objs, fields, batch_size)


class GuardedAllVersionsManager(
    models.Manager.from_queryset(EvalTemplateVersionQuerySet)  # type: ignore[misc]
):
    """Every version, including soft-deleted ones (also the base manager)."""


class GuardedNoWorkspaceVersionManager(NoWorkspaceFilterManager):
    _queryset_class = EvalTemplateVersionQuerySet


class EvalTemplateVersionManager(models.Manager):
    """Custom manager for EvalTemplateVersion with helper methods."""

    _queryset_class = EvalTemplateVersionQuerySet

    # Sentinel used to distinguish "caller did not pass this column" from
    # "caller passed None on purpose". When a caller doesn't pass a column,
    # we snapshot the template's current value. When a caller explicitly
    # passes None, we store None (e.g. composite versions don't have a
    # threshold).
    _UNSET = object()

    def create_version(
        self,
        eval_template,
        prompt_messages=None,
        config_snapshot=None,
        criteria=None,
        model=None,
        user=None,
        organization=None,
        workspace=None,
        # Column-level snapshot fields. If a caller passes _UNSET (the default),
        # we copy the value from the template at version-creation time so the
        # snapshot is faithful regardless of caller behavior. Explicit None or
        # other values are honored verbatim.
        output_type_normalized=_UNSET,
        pass_threshold=_UNSET,
        choice_scores=_UNSET,
        error_localizer_enabled=_UNSET,
        eval_tags=_UNSET,
        choices=_UNSET,
        multi_choice=_UNSET,
        created_source=None,
        previous_default_version_id=None,
        restore=False,
        set_default=_UNSET,
        make_default=_UNSET,
    ):
        """
        Create a new version for an eval template.
        Auto-increments version_number based on existing versions.
        Uses select_for_update to prevent race conditions.

        Snapshot columns (output_type_normalized, pass_threshold, choice_scores,
        error_localizer_enabled, eval_tags) default to capturing the current
        template value at version-creation time. Pass an explicit value to
        override (e.g. composite versions that don't carry these fields).

        ``restore=True`` marks ``config_snapshot`` as a saved version's
        snapshot copied by a restore: it is stored as given.

        ``make_default=False`` (or legacy alias ``set_default=False``) creates a
        non-default version (for example, a dataset column's pinned version)
        without replacing the template's active default.
        """
        if make_default is not self._UNSET and set_default is not self._UNSET:
            if bool(make_default) != bool(set_default):
                raise TypeError(
                    "create_version() received conflicting values for make_default and set_default"
                )
            effective_default = bool(make_default)
        elif make_default is not self._UNSET:
            effective_default = bool(make_default)
        elif set_default is not self._UNSET:
            effective_default = bool(set_default)
        else:
            effective_default = True

        # Resolve snapshot columns from template defaults when caller didn't
        # pass them. Done outside the atomic block — these are just attribute
        # reads on the in-memory eval_template instance.
        if output_type_normalized is self._UNSET:
            output_type_normalized = eval_template.output_type_normalized
        if pass_threshold is self._UNSET:
            pass_threshold = eval_template.pass_threshold
        if choice_scores is self._UNSET:
            choice_scores = eval_template.choice_scores
        if error_localizer_enabled is self._UNSET:
            error_localizer_enabled = eval_template.error_localizer_enabled
        if eval_tags is self._UNSET:
            # ArrayField → list copy so later mutations to template.eval_tags
            # don't propagate into the immutable version snapshot.
            eval_tags = list(eval_template.eval_tags or [])
        if choices is self._UNSET:
            choices = copy.deepcopy(eval_template.choices)
        if multi_choice is self._UNSET:
            multi_choice = eval_template.multi_choice

        with transaction.atomic():
            # Lock the parent template row to serialize concurrent create_version
            # calls. select_for_update on the versions queryset alone locks the
            # existing rows, but locks NOTHING when the template has zero
            # versions yet — two racing first-creates would both proceed and
            # both flag v1 as default. Locking the template row closes that.
            # Use no_workspace_objects to avoid the LEFT JOIN that
            # BaseModelManager adds (Postgres rejects SELECT FOR UPDATE on the
            # nullable side of an outer join).
            EvalTemplate.no_workspace_objects.select_for_update().filter(
                pk=eval_template.pk
            ).first()

            last_version = (
                self.filter(eval_template=eval_template)
                .order_by("-version_number")
                .values_list("version_number", flat=True)
                .first()
            )
            next_version = (last_version or 0) + 1

            if effective_default:
                self.filter(eval_template=eval_template, is_default=True).update(
                    is_default=False
                )

            # hook(F68): retain the jury definition with each composite version.
            from model_hub.services.jury_versions import snapshot_jury

            config_snapshot = snapshot_jury(eval_template, config_snapshot, restore)
            version = self.create(
                eval_template=eval_template,
                version_number=next_version,
                prompt_messages=prompt_messages or [],
                config_snapshot=config_snapshot or {},
                criteria=criteria or "",
                model=model or "",
                is_default=effective_default,
                created_by=user,
                organization=organization,
                workspace=workspace,
                output_type_normalized=output_type_normalized,
                pass_threshold=pass_threshold,
                choice_scores=choice_scores,
                error_localizer_enabled=error_localizer_enabled,
                eval_tags=eval_tags,
                choices=choices,
                multi_choice=multi_choice,
                created_source=created_source,
                previous_default_version_id=previous_default_version_id,
            )

            return version

    def get_default(self, eval_template):
        """Get the default (active) version for a template.

        Falls back to the highest version_number when no version is flagged
        default (or the flagged one is deleted). version_number
        auto-increments on save, so the highest number is always the
        most-recently created version; ordering by it hits the existing
        (eval_template, version_number) integer index.
        """
        version = self.filter(
            eval_template=eval_template, is_default=True, deleted=False
        ).first()
        if version is None:
            version = (
                self.filter(eval_template=eval_template, deleted=False)
                .order_by("-version_number")
                .first()
            )
        return version

    def get_defaults(self, eval_templates):
        """``get_default`` for each of many templates, in one query: the version
        flagged default, else the highest version number, among the live ones.
        Returns ``{template id: version}``; a template with no live version is
        absent."""
        ids = [template.id for template in eval_templates]
        if not ids:
            return {}
        # The flagged version sorts first, then the newest; one row a template.
        rows = (
            self.filter(eval_template_id__in=ids, deleted=False)
            .order_by("eval_template_id", "-is_default", "-version_number")
            .distinct("eval_template_id")
        )
        return {cast("EvalTemplateVersion", row).eval_template_id: row for row in rows}

    def resolve_for_metric(self, user_eval_metric):
        """Version that will actually run for a UserEvalMetric.

        Single authoritative home for the pin rule used by every stamping
        site (playground, dataset single/batch, EvaluationRunner): a live
        pinned version wins; a soft-deleted pin falls back to the template
        default; no pin means the template default. Returns None only when
        the template has no versions at all.
        """
        if getattr(user_eval_metric, "pinned_version_id", None):
            pinned = user_eval_metric.pinned_version
            if pinned and not getattr(pinned, "deleted", False):
                return pinned
        return self.get_default(user_eval_metric.template)


class EvalTemplateVersion(ModelBaseModel):
    """
    Immutable version snapshot of an EvalTemplate's configuration.

    Each version captures the prompt/instructions, config, model, and criteria
    at a point in time. Versions are numbered sequentially (1, 2, 3...).
    One version per template is marked as default (the active version).
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    eval_template = models.ForeignKey(
        EvalTemplate,
        on_delete=models.CASCADE,
        related_name="versions",
    )
    version_number = models.IntegerField(
        help_text="Sequential version number (1, 2, 3...)",
    )
    prompt_messages = models.JSONField(
        default=list,
        blank=True,
        help_text='Prompt messages: [{"role": "system", "content": "..."}]',
    )
    config_snapshot = models.JSONField(
        default=dict,
        blank=True,
        help_text="Snapshot of the template config at this version",
    )
    criteria = models.TextField(
        blank=True,
        default="",
        help_text="Instructions/criteria text at this version",
    )
    model = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Model used at this version",
    )
    is_default = models.BooleanField(
        default=False,
        help_text="Whether this is the active/default version",
    )
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="eval_versions",
    )
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="eval_versions",
    )
    workspace = models.ForeignKey(
        "accounts.Workspace",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="eval_versions",
    )

    # --- Column-level snapshot fields (TH-4787) ---
    # These mirror the EvalTemplate columns that aren't part of `config`.
    # Captured at version-creation time so a restore is lossless. All are
    # nullable: NULL means "this version pre-dates the snapshot fix" — the
    # restore views skip restoring NULL fields and leave the template's
    # current value intact in that case.
    output_type_normalized = models.CharField(
        max_length=20,
        choices=EvalTemplate.OutputTypeNormalized.choices,
        null=True,
        blank=True,
        help_text=(
            "Normalized output type at this version: pass_fail, percentage, "
            "deterministic. NULL on pre-snapshot versions."
        ),
    )
    pass_threshold = models.FloatField(
        null=True,
        blank=True,
        help_text=(
            "Pass threshold at this version (0.0-1.0). NULL on pre-snapshot versions."
        ),
    )
    choice_scores = models.JSONField(
        null=True,
        blank=True,
        help_text=(
            "Choice→score mapping at this version. NULL on pre-snapshot versions."
        ),
    )
    error_localizer_enabled = models.BooleanField(
        null=True,
        blank=True,
        help_text=(
            "Whether error localization was enabled at this version. NULL "
            "on pre-snapshot versions."
        ),
    )
    eval_tags = ArrayField(
        models.CharField(max_length=100),
        null=True,
        blank=True,
        help_text="Eval tags at this version. NULL on pre-snapshot versions.",
    )
    choices = models.JSONField(
        null=True,
        blank=True,
        help_text="Choice labels at this version. NULL on pre-snapshot versions.",
    )
    multi_choice = models.BooleanField(
        null=True,
        blank=True,
        help_text="Whether several choices may be picked at this version. NULL on pre-snapshot versions.",
    )
    created_source = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        default=None,
        help_text=(
            "Origin marker for automated passes (such as 'alignment_pass'); "
            "NULL for normal user-created versions."
        ),
    )
    previous_default_version_id = models.UUIDField(
        null=True,
        blank=True,
        default=None,
        help_text=(
            "Default version UUID replaced by an automated alignment pass; "
            "NULL for normal user-created versions."
        ),
    )

    objects = EvalTemplateVersionManager()  # type: ignore[misc, assignment]

    # Keep all_objects for accessing all versions including deleted
    all_objects = GuardedAllVersionsManager()  # type: ignore[misc]
    no_workspace_objects = GuardedNoWorkspaceVersionManager()  # type: ignore[misc]

    def save(self, *args, **kwargs):
        """Refuse to change the content of a saved version.

        A new row saves freely; an existing row may only change the
        bookkeeping fields in ``EVAL_VERSION_MUTABLE_FIELDS``.
        """
        if not self._state.adding:
            update_fields = kwargs.get(
                "update_fields", args[3] if len(args) > 3 else None
            )
            if update_fields is not None:
                _refuse_content_update(type(self), update_fields)
            else:
                stored = (
                    type(self)
                    ._base_manager.filter(pk=self.pk)
                    .values(*self._content_field_names())
                    .first()
                )
                if stored is not None:
                    changed = [
                        name
                        for name, value in stored.items()
                        if getattr(self, name) != value
                    ]
                    _refuse_content_update(type(self), changed)
        super().save(*args, **kwargs)

    @classmethod
    def _content_field_names(cls):
        return [
            f.attname
            for f in cls._meta.concrete_fields
            if f.name not in EVAL_VERSION_MUTABLE_FIELDS
            and f.name not in ("id", "created_at")
        ]

    class Meta:
        db_table = "model_hub_eval_template_version"
        base_manager_name = "all_objects"
        ordering = ["-version_number"]
        constraints = [
            models.UniqueConstraint(
                fields=["eval_template", "version_number"],
                condition=Q(deleted=False),
                name="unique_version_per_template",
            ),
            models.UniqueConstraint(
                fields=["eval_template"],
                condition=Q(is_default=True, deleted=False),
                name="unique_default_version_per_template",
            ),
        ]
        indexes = [
            models.Index(fields=["eval_template", "is_default"]),
            models.Index(fields=["eval_template", "version_number"]),
        ]

    def __str__(self):
        return f"V{self.version_number} of {self.eval_template_id}"


# =============================================================================
# Composite Eval (Phase 7)
# =============================================================================


class CompositeEvalChild(ModelBaseModel):
    """
    Through-model linking a parent composite EvalTemplate to its child eval templates.
    Maintains ordering and optional version pinning.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    parent = models.ForeignKey(
        EvalTemplate,
        on_delete=models.CASCADE,
        related_name="composite_children",
        help_text="The composite (parent) eval template",
    )
    child = models.ForeignKey(
        EvalTemplate,
        on_delete=models.CASCADE,
        related_name="composite_parents",
        help_text="The child eval template included in this composite",
    )
    order = models.IntegerField(
        default=0,
        help_text="Display order within the composite (0-indexed)",
    )
    pinned_version = models.ForeignKey(
        EvalTemplateVersion,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        help_text="Optionally pin to a specific version of the child eval",
    )
    weight = models.FloatField(
        default=1.0,
        help_text="Weight for weighted aggregation (0.0-10.0)",
    )
    config = models.JSONField(
        null=True,
        blank=True,
        help_text="Per-binding child eval runtime config overrides.",
    )

    class Meta:
        db_table = "model_hub_composite_eval_child"
        ordering = ["order"]
        constraints = [
            models.UniqueConstraint(
                fields=["parent", "child"],
                condition=Q(deleted=False),
                name="unique_child_per_composite",
            ),
        ]
        indexes = [
            models.Index(fields=["parent", "order"]),
        ]

    def __str__(self):
        return f"Child #{self.order} of {self.parent_id}"


# =============================================================================
# Ground Truth (Phase 9)
# =============================================================================


class EvalGroundTruth(ModelBaseModel):
    """
    Stores ground truth data for an eval template.
    Data is stored as JSON rows with column headers.
    Embeddings are generated asynchronously for similarity-based retrieval.
    """

    class EmbeddingStatus(models.TextChoices):
        PENDING = "pending", "Pending"
        PROCESSING = "processing", "Processing"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"

    EMBEDDING_STATUS_CHOICES = EmbeddingStatus.choices

    STORAGE_TYPE_CHOICES = [
        ("db", "Database"),
        ("s3", "S3"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    eval_template = models.ForeignKey(
        EvalTemplate,
        on_delete=models.CASCADE,
        related_name="ground_truths",
    )
    name = models.CharField(max_length=255, help_text="Ground truth dataset name")
    description = models.TextField(
        blank=True,
        default="",
        help_text="Optional description of the dataset",
    )
    file_name = models.CharField(
        max_length=500,
        blank=True,
        default="",
        help_text="Original uploaded file name",
    )
    columns = models.JSONField(
        default=list,
        blank=True,
        help_text='Column headers: ["input", "expected_output", ...]',
    )
    data = models.JSONField(
        default=list,
        blank=True,
        help_text='Row data: [{"input": "...", "expected_output": "..."}, ...]',
    )
    row_count = models.IntegerField(default=0)
    variable_mapping = models.JSONField(
        null=True,
        blank=True,
        help_text='Maps eval variables to ground truth columns: {"ground_truth": "expected_output"}',
    )
    role_mapping = models.JSONField(
        null=True,
        blank=True,
        help_text=(
            "Maps semantic roles to GT columns for few-shot formatting: "
            '{"input": "question_col", "expected_output": "answer_col", '
            '"score": "score_col", "reasoning": "notes_col"}'
        ),
    )

    # Embedding fields
    embedding_status = models.CharField(
        max_length=20,
        choices=EmbeddingStatus.choices,
        default=EmbeddingStatus.PENDING,
        help_text="Status of embedding generation for this dataset",
    )
    embedding_model = models.CharField(
        max_length=100,
        default="text-embedding-3-small",
        help_text="Model used for generating embeddings",
    )
    embedded_row_count = models.IntegerField(
        default=0,
        help_text="Number of rows that have been embedded so far",
    )

    # Storage fields
    storage_type = models.CharField(
        max_length=10,
        choices=STORAGE_TYPE_CHOICES,
        default="db",
        help_text="Where the raw data is stored (db for small, s3 for large)",
    )
    s3_key = models.CharField(
        max_length=1000,
        blank=True,
        default="",
        help_text="S3 object key if storage_type='s3'",
    )

    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="eval_ground_truths",
    )
    workspace = models.ForeignKey(
        "accounts.Workspace",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="eval_ground_truths",
    )

    is_active = models.BooleanField(default=False)
    enabled = models.BooleanField(default=False)
    max_examples = models.PositiveSmallIntegerField(default=3)
    similarity_threshold = models.FloatField(default=0.7)

    class Meta:
        db_table = "model_hub_eval_ground_truth"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["eval_template", "created_at"]),
        ]
        constraints = [
            # nulls_distinct=False so NULL workspace rows still collide on (template, org).
            models.UniqueConstraint(
                fields=["eval_template", "organization", "workspace"],
                condition=Q(deleted=False, is_active=True),
                name="uniq_active_gt_per_tenant_template",
                nulls_distinct=False,
            ),
        ]

    def __str__(self):
        return f"GroundTruth '{self.name}' for {self.eval_template_id}"


class EvalGroundTruthEmbedding(models.Model):
    """
    Stores per-row embeddings for ground truth similarity search.
    One embedding per row in the parent ground truth dataset.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    ground_truth = models.ForeignKey(
        EvalGroundTruth,
        on_delete=models.CASCADE,
        related_name="embeddings",
    )
    row_index = models.IntegerField(
        help_text="Index of this row in the parent dataset's data array",
    )
    text_content = models.TextField(
        help_text="The text that was embedded (concatenated column values)",
    )
    embedding = models.JSONField(
        help_text="Embedding vector as list of floats",
    )
    row_data = models.JSONField(
        help_text="The full row dict from the parent dataset",
    )

    class Meta:
        db_table = "model_hub_eval_ground_truth_embedding"
        ordering = ["row_index"]
        indexes = [
            models.Index(fields=["ground_truth", "row_index"]),
        ]
        unique_together = [("ground_truth", "row_index")]

    def __str__(self):
        return f"Embedding row {self.row_index} of GT {self.ground_truth_id}"
