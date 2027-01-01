"""
Type definitions and dataclasses for model_hub
"""

from dataclasses import dataclass
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator

from agentic_eval.core.utils.reasoning_capabilities import (
    ReasoningEffortLevel,
    validate_judge_model_params,
    validate_reasoning_effort,
)


@dataclass
class ConversionResult:
    """Result of converting a single cell during datatype conversion"""

    cell_id: str
    success: bool
    new_value: Optional[str]
    status: str
    value_infos: dict
    error_message: Optional[str] = None


# =============================================================================
# Eval List Types (Phase 1)
# =============================================================================


class EvalListFilters(BaseModel):
    """Filters for the eval template list endpoint."""

    eval_type: list[Literal["llm", "code", "agent"]] | None = None
    output_type: list[Literal["pass_fail", "percentage", "deterministic"]] | None = None
    template_type: list[Literal["single", "composite"]] | None = None
    tags: list[str] | None = None
    created_by: list[str] | None = None


class EvalListRequest(BaseModel):
    """Request schema for POST /model-hub/eval-templates/list/"""

    page: int = Field(default=0, ge=0)
    page_size: int = Field(default=25, ge=1, le=100)
    search: str | None = None
    owner_filter: Literal["all", "user", "system"] = "all"
    filters: EvalListFilters | None = None
    sort_by: Literal["name", "updated_at", "created_at"] = "updated_at"
    sort_order: Literal["asc", "desc"] = "desc"


class ThirtyDayDataPoint(BaseModel):
    """Single data point for 30-day sparkline charts."""

    timestamp: str
    value: float


class EvalListItem(BaseModel):
    """Single item in the eval template list response."""

    jev_mapping: dict | None = None
    model: str | None = None

    id: str
    name: str
    display_name: str | None = None
    template_type: Literal["single", "composite"]
    eval_type: Literal["llm", "code", "agent", "dag", "remote"]
    output_type: Literal["pass_fail", "percentage", "deterministic"]
    owner: Literal["system", "user"]
    created_by_name: str
    version_count: int
    current_version: str
    last_updated: str
    thirty_day_chart: list[ThirtyDayDataPoint]
    thirty_day_error_rate: list[ThirtyDayDataPoint]
    thirty_day_run_count: int
    tags: list[str]


class EvalListResponse(BaseModel):
    """Response schema for POST /model-hub/eval-templates/list/"""

    items: list[EvalListItem]
    total: int
    page: int
    page_size: int
    # Evaluators per category (EVAL_CATEGORY_TAGS) under every filter but `tags`.
    category_counts: dict[str, int] = Field(default_factory=dict)


class BulkDeleteRequest(BaseModel):
    """Request schema for POST /model-hub/eval-templates/bulk-delete/"""

    template_ids: list[str] = Field(min_length=1, max_length=100)


class BulkDeleteResponse(BaseModel):
    """Response schema for POST /model-hub/eval-templates/bulk-delete/"""

    deleted_count: int


# =============================================================================
# Eval Create Types (Phase 3)
# =============================================================================


class EvalCreateRequest(BaseModel):
    """Request schema for POST /model-hub/eval-templates/create-v2/"""

    class Config:
        extra = "forbid"

    jev_mapping: dict | None = None
    multi_choice: bool = False
    input_data_types: dict | None = None

    name: str = Field(min_length=0, max_length=255, default="")
    is_draft: bool = False
    eval_type: Literal["llm", "code", "agent"] = "llm"
    instructions: str = Field(default="", max_length=100000)
    model: str = Field(default="turing_large", max_length=255)
    output_type: Literal["pass_fail", "percentage", "deterministic"] = "pass_fail"
    pass_threshold: float = Field(default=0.5, ge=0.0, le=1.0)
    choice_scores: dict[str, float] | None = None
    description: str | None = None
    tags: list[str] = Field(default_factory=list)
    check_internet: bool = False
    # Code eval fields
    code: str | None = Field(default=None, max_length=100000)
    code_language: Literal["python", "javascript"] | None = None
    # LLM-as-a-judge fields
    messages: list[dict] | None = (
        None  # [{role: "system"|"user"|"assistant", content: "..."}]
    )
    few_shot_examples: list[dict] | None = (
        None  # [{input: "...", output: "...", score: "..."}]
    )
    # Agent eval fields
    mode: Literal["auto", "agent", "quick"] | None = None
    tools: dict | None = None  # {internet: bool, connectors: [str]}
    knowledge_bases: list[str] | None = None
    data_injection: dict | None = (
        None  # {variables_only, dataset_row, trace_context, ...}
    )
    summary: dict | None = None  # {type: short|long|concise|custom, custom: str}
    # Error Localization — mirrors EvalUpdateRequest. Without this here the
    # FE's create payload (which always includes the toggle value) is
    # rejected by `extra="forbid"`.
    error_localizer_enabled: bool = False
    # Template format — determines how variables are extracted
    template_format: Literal["mustache", "jinja"] = "mustache"
    # Judge model generation parameters (temperature, max_tokens, reasoning_effort)
    model_params: dict[str, Any] | None = None
    reasoning_effort: ReasoningEffortLevel | None = None

    @field_validator("reasoning_effort", mode="before")
    @classmethod
    def _validate_reasoning_effort(cls, value: Any) -> ReasoningEffortLevel | None:
        return validate_reasoning_effort(value)

    @field_validator("model_params", mode="before")
    @classmethod
    def _validate_model_params(cls, value: Any) -> dict[str, Any] | None:
        return validate_judge_model_params(value)


class EvalCreateResponse(BaseModel):
    """Response schema for POST /model-hub/eval-templates/create-v2/"""

    id: str
    name: str
    version: str


# =============================================================================
# Eval Detail Types (Phase 4)
# =============================================================================


class EvalDetailResponse(BaseModel):
    """Response schema for GET /model-hub/eval-templates/{id}/detail/"""

    jev_mapping: dict | None = None

    id: str
    name: str
    description: str | None = None
    template_type: Literal["single", "composite"] = "single"
    eval_type: Literal["llm", "code", "agent", "dag", "remote"] = "llm"
    instructions: str | None = None
    model: str | None = None
    output_type: Literal["pass_fail", "percentage", "deterministic"] = "percentage"
    pass_threshold: float = 0.5
    choice_scores: dict[str, float] | None = None
    choices: list | dict | None = None
    multi_choice: bool = False
    # Code eval fields (exposed at top level for convenience)
    code: str | None = None
    code_language: str | None = None
    required_keys: list[str] = Field(default_factory=list)
    owner: Literal["system", "user"] = "user"
    created_by_name: str = ""
    version_count: int = 1
    current_version: str = "V1"
    has_unsaved_changes: bool = False
    tags: list[str] = Field(default_factory=list)
    check_internet: bool = False
    error_localizer_enabled: bool = False
    template_format: Literal["mustache", "jinja"] = "mustache"
    model_params: dict[str, Any] | None = None
    reasoning_effort: ReasoningEffortLevel | None = None
    # Composite aggregation config (only meaningful when template_type == "composite")
    aggregation_enabled: bool = True
    aggregation_function: str = "weighted_avg"
    composite_child_axis: str = ""
    config: dict | None = None
    created_at: str = ""
    updated_at: str = ""


class EvalUpdateRequest(BaseModel):
    """Request schema for PUT /model-hub/eval-templates/{id}/update/"""

    class Config:
        extra = "forbid"

    jev_mapping: dict | None = None
    input_data_types: dict | None = None

    name: str | None = None
    eval_type: Literal["llm", "code", "agent"] | None = None
    instructions: str | None = None
    model: str | None = None
    output_type: Literal["pass_fail", "percentage", "deterministic"] | None = None
    pass_threshold: float | None = Field(default=None, ge=0.0, le=1.0)
    choice_scores: dict[str, float] | None = None
    multi_choice: bool | None = None
    description: str | None = None
    tags: list[str] | None = None
    check_internet: bool | None = None
    # Code eval fields
    code: str | None = None
    code_language: Literal["python", "javascript"] | None = None
    # LLM-as-a-judge fields
    messages: list[dict] | None = None
    few_shot_examples: list[dict] | None = None
    # Agent eval fields
    mode: Literal["auto", "agent", "quick"] | None = None
    tools: dict | None = None
    knowledge_bases: list[str] | None = None
    data_injection: dict | None = None
    summary: dict | None = None
    # Error Localization (Phase 19)
    error_localizer_enabled: bool | None = None
    # Draft → publish
    publish: bool | None = None
    is_draft: bool = False
    # Template format
    template_format: Literal["mustache", "jinja"] | None = None
    # Judge model generation parameters (temperature, max_tokens, reasoning_effort)
    model_params: dict[str, Any] | None = None
    reasoning_effort: ReasoningEffortLevel | None = None

    @field_validator("reasoning_effort", mode="before")
    @classmethod
    def _validate_reasoning_effort(cls, value: Any) -> ReasoningEffortLevel | None:
        return validate_reasoning_effort(value)

    @field_validator("model_params", mode="before")
    @classmethod
    def _validate_model_params(cls, value: Any) -> dict[str, Any] | None:
        return validate_judge_model_params(value)


class EvalUpdateResponse(BaseModel):
    """Response schema for PUT /model-hub/eval-templates/{id}/update/"""

    id: str
    name: str
    updated: bool = True


class PlaygroundEvalResponse(BaseModel):
    """Response schema for POST /model-hub/eval-playground/ and related
    single-run evaluation endpoints.

    `output` shape is derived from the template's output_type + choice_scores:
      - Pass/Fail                            -> "Passed" | "Failed"                    (str)
      - score alone                          -> 0.7                                    (float)
      - choices single, no choice_scores     -> "Good"                                 (str)
      - choices multi, no choice_scores      -> ["A", "B"]                             (list)
      - score + choice_scores                -> {"score": 0.7, "choice": "Good"}       (dict)
      - choices + choice_scores single-pick  -> {"score": 0.7, "choice": "Good"}       (dict)
      - choices + choice_scores multi-choice -> {"score": 0.5, "choices": ["A", "B"]}  (dict)

    `log_id` is None when APICallLog is not written for this run.
    `ground_truth_examples` is omitted when GT is not configured on the template."""

    output: str | float | list | dict | None = None
    reason: Optional[str] = None
    model: Optional[str] = None
    metadata: Any = None
    output_type: Optional[str] = None
    log_id: Optional[str] = None
    ground_truth_examples: Optional[list] = None
    warnings: Optional[list] = None
    ran_working_copy: bool = False


# =============================================================================
# Eval Versioning Types (Phase 5)
# =============================================================================


class EvalVersionItem(BaseModel):
    """Single version in the version list."""

    jev_mapping: dict | None = None

    id: str
    version_number: int
    is_default: bool
    criteria: str = ""
    model: str = ""
    config_snapshot: dict = Field(default_factory=dict)
    created_by_name: str = ""
    created_by_email: str = ""
    created_at: str = ""
    # Column-level snapshot fields (mirror VERSION_SNAPSHOT_FIELDS in model_hub/services/eval_template_as_of.py).
    prompt_messages: list = Field(default_factory=list)
    output_type_normalized: str | None = None
    pass_threshold: float | None = None
    choice_scores: dict | None = None
    error_localizer_enabled: bool | None = None
    multi_choice: bool | None = None
    choices: list | dict | None = None
    eval_tags: list = Field(default_factory=list)
    choices_map: dict = Field(default_factory=dict)
    # Test panel inputs saved with the version (display state only).
    test_mapping: dict | None = None


class EvalVersionListResponse(BaseModel):
    """Response for GET /model-hub/eval-templates/{id}/versions/"""

    template_id: str
    versions: list[EvalVersionItem]
    total: int


class CreateVersionRequest(BaseModel):
    """Request for POST /model-hub/eval-templates/{id}/versions/create/"""

    jev_mapping: dict | None = None

    criteria: str | None = None
    model: str | None = None
    config_snapshot: dict | None = None
    # Test panel inputs to save with the version; see
    # model_hub/services/eval_test_mapping.py for the shape.
    test_mapping: dict | None = None


class CreateVersionResponse(BaseModel):
    """Response for POST /model-hub/eval-templates/{id}/versions/create/"""

    id: str
    version_number: int
    is_default: bool
    test_mapping: dict | None = None


# =============================================================================
# Composite Eval Types (Phase 7)
# =============================================================================


AGGREGATION_FUNCTIONS = ["weighted_avg", "avg", "min", "max", "pass_rate"]
COMPOSITE_CHILD_AXES = ["pass_fail", "percentage", "choices", "code"]


class CompositeChildItem(BaseModel):
    """A child eval within a composite."""

    child_id: str
    child_name: str
    order: int
    eval_type: str = "llm"
    pinned_version_id: str | None = None
    pinned_version_number: int | None = None
    weight: float = 1.0
    config: dict[str, Any] = Field(default_factory=dict)
    # Populated from the child template's config so the EvalPicker can
    # show a single combined mapping panel for composites. Empty for
    # children with no declared required variables.
    required_keys: list[str] = Field(default_factory=list)


class CompositeCreateRequest(BaseModel):
    """Request for POST /model-hub/eval-templates/create-composite/"""

    name: str = Field(min_length=1, max_length=255)
    description: str | None = None
    tags: list[str] = Field(default_factory=list)
    child_template_ids: list[str] = Field(min_length=1, max_length=50)
    aggregation_enabled: bool = True
    aggregation_function: str = "weighted_avg"
    child_weights: dict[str, float] | None = None
    child_pinned_versions: dict[str, str | None] | None = None
    child_configs: dict[str, dict[str, Any]] | None = None
    # Empty string means legacy / unset: no homogeneity enforcement.
    # Frontend always sends a real axis.
    composite_child_axis: str = ""


class CompositeCreateResponse(BaseModel):
    """Response for POST /model-hub/eval-templates/create-composite/"""

    id: str
    name: str
    template_type: str = "composite"
    aggregation_enabled: bool = True
    aggregation_function: str = "weighted_avg"
    composite_child_axis: str = ""
    children: list[CompositeChildItem]


class CompositeDetailResponse(BaseModel):
    """Response for GET /model-hub/eval-templates/{id}/composite/"""

    id: str
    name: str
    description: str | None = None
    template_type: str = "composite"
    aggregation_enabled: bool = True
    aggregation_function: str = "weighted_avg"
    composite_child_axis: str = ""
    children: list[CompositeChildItem]
    tags: list[str]
    created_at: str = ""
    updated_at: str = ""
    version_number: int | None = None


class CompositeUpdateRequest(BaseModel):
    """Request for PATCH /model-hub/eval-templates/{id}/composite/

    All fields are optional. Only supplied fields are updated. Passing
    `child_template_ids` replaces the child list entirely.
    """

    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = None
    tags: list[str] | None = None
    aggregation_enabled: bool | None = None
    aggregation_function: str | None = None
    child_template_ids: list[str] | None = Field(
        default=None, min_length=1, max_length=50
    )
    child_weights: dict[str, float] | None = None
    child_pinned_versions: dict[str, str | None] | None = None
    child_configs: dict[str, dict[str, Any]] | None = None
    composite_child_axis: str | None = None


class CompositeExecuteRequest(BaseModel):
    """Request for POST /model-hub/eval-templates/{id}/composite/execute/"""

    mapping: dict[str, Any]
    model: str | None = None
    config: dict[str, Any] = Field(default_factory=dict)
    error_localizer: bool = False
    input_data_types: dict[str, str] = Field(default_factory=dict)
    span_context: dict | None = None
    trace_context: dict | None = None
    session_context: dict | None = None
    call_context: dict | None = None
    row_context: dict | None = None


class CompositeAdhocExecuteRequest(BaseModel):
    """Request for POST /model-hub/eval-templates/composite/execute-adhoc/

    Run a composite eval without persisting it. Used by the eval create
    page so users can test a composite configuration before saving.
    """

    child_template_ids: list[str] = Field(min_length=1, max_length=50)
    aggregation_enabled: bool = True
    aggregation_function: str = "weighted_avg"
    composite_child_axis: str = ""
    child_weights: dict[str, float] | None = None
    child_configs: dict[str, dict[str, Any]] | None = None
    pass_threshold: float = 0.5

    mapping: dict[str, Any]
    model: str | None = None
    config: dict[str, Any] = Field(default_factory=dict)
    error_localizer: bool = False
    input_data_types: dict[str, str] = Field(default_factory=dict)
    span_context: dict | None = None
    trace_context: dict | None = None
    session_context: dict | None = None
    call_context: dict | None = None
    row_context: dict | None = None


class CompositeChildResult(BaseModel):
    """Result of executing a single child eval within a composite."""

    child_id: str
    child_name: str
    order: int
    score: float | None = None
    output: Any = None
    reason: str | None = None
    output_type: str | None = None
    status: str = "completed"
    error: str | None = None
    log_id: str | None = None
    weight: float = 1.0
    error_localizer_result: dict | None = None


class CompositeExecuteResponse(BaseModel):
    """Response for POST /model-hub/eval-templates/{id}/composite/execute/"""

    composite_id: str
    composite_name: str
    aggregation_enabled: bool
    aggregation_function: str | None = None
    aggregate_score: float | None = None
    aggregate_pass: bool | None = None
    children: list[CompositeChildResult]
    summary: str | None = None
    error_localizer_results: dict | None = None
    total_children: int
    completed_children: int
    failed_children: int
    evaluation_id: str | None = None


# =============================================================================
# Ground Truth Types (Phase 9)
# =============================================================================


MappingValue = str | list[str]


class GroundTruthUploadRequest(BaseModel):
    """Request for POST /model-hub/eval-templates/{id}/ground-truth/upload/ (JSON body)"""

    name: str = Field(min_length=1, max_length=255)
    description: str = ""
    file_name: str = ""
    columns: list[str]
    data: list[dict]
    variable_mapping: dict[str, MappingValue] | None = None
    role_mapping: dict[str, MappingValue] | None = None


class GroundTruthItem(BaseModel):
    """Single ground truth dataset."""

    id: str
    name: str
    description: str = ""
    file_name: str = ""
    columns: list[str]
    row_count: int
    variable_mapping: dict[str, MappingValue] | None = None
    role_mapping: dict[str, MappingValue] | None = None
    embedding_status: str = "pending"
    embedded_row_count: int = 0
    storage_type: str = "db"
    created_at: str = ""
    embeddings_stale: bool = False
    is_active: bool = False
    enabled: bool = True
    max_examples: int = 3
    similarity_threshold: float = 0.7


class GroundTruthRuntimeConfig(BaseModel):
    """Per-tenant runtime knobs that drive GT retrieval at eval time."""

    enabled: bool
    ground_truth_id: str
    max_examples: int
    similarity_threshold: float


class GroundTruthSetupResult(BaseModel):
    """Shape returned by GroundTruthService.update_setup."""

    id: str
    template_id: str
    variable_mapping: dict[str, MappingValue] | None = None
    role_mapping: dict[str, MappingValue] | None = None
    embedding_status: str
    embeddings_stale: bool = False
    config: GroundTruthRuntimeConfig


class GroundTruthListResponse(BaseModel):
    """Response for GET /model-hub/eval-templates/{id}/ground-truth/"""

    template_id: str
    items: list[GroundTruthItem]
    total: int


class GroundTruthUploadResponse(BaseModel):
    """Response for POST /model-hub/eval-templates/{id}/ground-truth/upload/"""

    id: str
    name: str
    row_count: int
    columns: list[str]
    embedding_status: str = "pending"


class GroundTruthDataResponse(BaseModel):
    """Response for GET /model-hub/ground-truth/{id}/data/"""

    id: str
    page: int
    page_size: int
    total_rows: int
    total_pages: int
    columns: list[str]
    rows: list[dict]


class GroundTruthStatusResponse(BaseModel):
    """Response for GET /model-hub/ground-truth/{id}/status/"""

    id: str
    embedding_status: str
    embedded_row_count: int
    total_rows: int
    progress_percent: float
    embeddings_stale: bool = False


# =============================================================================
# Usage & Feedback Types (Phase 10)
# =============================================================================


class EvalUsageStats(BaseModel):
    """Usage statistics for an eval template."""

    template_id: str
    total_runs: int = 0
    runs_last_30_days: int = 0
    success_count: int = 0
    error_count: int = 0
    pass_rate: float = 0.0
    avg_runtime_ms: float = 0.0


class FeedbackItem(BaseModel):
    """Single feedback entry."""

    id: str
    value: str
    explanation: str | None = None
    source: str = ""
    created_at: str = ""


class EvalFeedbackResponse(BaseModel):
    """Response for GET /model-hub/eval-templates/{id}/feedback/"""

    template_id: str
    items: list[FeedbackItem]
    total: int


# =============================================================================
# Version Comparison Types (Phase 12)
# =============================================================================


class VersionDiff(BaseModel):
    """Diff between two versions of an eval template."""

    field: str
    version_a_value: str | None = None
    version_b_value: str | None = None
    changed: bool = False


class VersionCompareResponse(BaseModel):
    """Response for GET /model-hub/eval-templates/{id}/versions/compare/"""

    template_id: str
    version_a: int
    version_b: int
    diffs: list[VersionDiff]
