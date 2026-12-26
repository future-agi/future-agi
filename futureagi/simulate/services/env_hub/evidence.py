"""Server-built Environment Hub eval cards and redacted train-split replays."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import random
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from types import MappingProxyType
from typing import Any
from urllib.parse import urlsplit

import structlog
from django.utils import timezone

from omega_hub.models import Publisher
from omega_hub.permissions import can_act_for_publisher, is_maintainer, org_level
from simulate.models.env_hub import (
    EnvHubAnswerExposure,
    EnvHubEntryStatus,
    EnvHubEvalCard,
    EnvHubReplay,
    EnvHubReplayOutcome,
    EnvHubVersion,
    EnvHubVisibility,
)
from simulate.models.harness_versioning import TaskSplit
from simulate.models.hosted_harness import (
    HostedHarnessArtifact,
    HostedHarnessJob,
    HostedHarnessReceipt,
)
from simulate.models.rl_evaluation import RlEvaluation, RlEvaluationTrial
from simulate.models.rl_session import RlSession
from simulate.serializers.env_hub import serialize_eval_card, serialize_replay
from simulate.services import (
    browser_surface,
    call_evidence,
    harness_storage,
    rl_runs,
    rl_sessions,
)
from simulate.services.env_hub.preview import PreviewSplit
from simulate.services.harness_source_inspection import SECRET_CONTENT_STR_PATTERNS
from simulate.services.hosted_harness import PLATFORM_FAILURE_DOMAINS
from simulate.services.rl_reward_definitions import (
    KNOWN_WEIGHTED_REWARDS,
    REWARD_DEFINITION,
)
from tfc.constants.levels import Level
from tfc.utils.private_storage import presign_private_object
from tfc.utils.storage_client import get_presigned_object_url, get_storage_client

logger = structlog.get_logger(__name__)

EVAL_CARD_SCHEMA_VERSION = "futureagi.eval-card.v1"
REPLAY_SCHEMA_VERSION = "futureagi.replay.v1"
MIN_COMPLETE_COVERAGE = 0.90
BOOTSTRAP_SAMPLES = 10_000
BOOTSTRAP_SEED = 20261222
MAX_REPLAY_DOCUMENT_BYTES = 256 * 1024

HUB_REPLAY_MEDIA_PREFIX = "harness-releases/env-hub/"
HUB_REPLAY_MEDIA_DIR = "harness-releases/env-hub/replays/"
REPLAY_MEDIA_URL_EXPIRES = timedelta(minutes=15)
REPLAY_MEDIA_URL_BUCKET_WINDOW = timedelta(minutes=5)

_WEIGHTED_REWARD_PREFIX = "futureagi.reward.weighted"
_REDACTED_MARKER = "[REDACTED]"
_MAX_AUTHORS = 20
_MAX_AUTHOR_CHARS = 120
_MAX_MODEL_LABEL_CHARS = 255
_MAX_LINKS = 20

HUB_TOKEN_CONTENT_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_])ohp_[A-Za-z0-9]{40}(?![A-Za-z0-9_])"
)

EVAL_CARD_TOP_LEVEL_KEYS = frozenset(
    {
        "schema_version",
        "env",
        "version",
        "authors",
        "framework",
        "tasks",
        "harness",
        "grading",
        "baselines",
        "models",
        "links",
        "date",
        "provenance",
        "coverage",
    }
)
EVAL_CARD_PROVENANCE_KEYS = frozenset(
    {
        "environment_digest",
        "suite_digest",
        "reward_definition",
        "weighted_reward_definition",
        "verifier_id",
        "public_exposure",
        "seeds",
    }
)
EVAL_CARD_COVERAGE_KEYS = frozenset(
    {
        "planned",
        "graded",
        "coverage_rate",
        "complete",
        "status",
        "ungraded",
    }
)
EVAL_CARD_MODEL_KEYS = frozenset({"name", "runs", "mean", "ci95"})

REPLAY_DOCUMENT_KEYS = frozenset(
    {"schema_version", "task_id", "outcome", "reward", "steps"}
)
REPLAY_MESSAGE_STEP_KEYS = frozenset({"index", "role", "text"})
REPLAY_TOOL_STEP_KEYS = frozenset(
    {"index", "role", "tool", "arguments", "ok", "output", "at"}
)

_FORBIDDEN_EVAL_CARD_CLIENT_KEYS = frozenset(
    {
        "document",
        "card",
        "eval_card",
        "mean",
        "ci95",
        "ci95_low",
        "ci95_high",
        "delta",
        "delta_low",
        "delta_high",
        "graded",
        "planned",
        "coverage",
        "provenance",
        "models",
        "baselines",
        "results",
        "scores",
        "trials",
    }
)
_PUBLISH_EVAL_CARD_ALLOWED_KEYS = frozenset(
    {
        "action",
        "version_id",
        "evaluation_id",
        "model_label",
        "baseline_card_id",
        "authors",
        "links",
    }
)
_WITHDRAW_EVAL_CARD_ALLOWED_KEYS = frozenset({"action", "card_id"})
_PREVIEW_REPLAY_ALLOWED_KEYS = frozenset(
    {"action", "version_id", "session_id", "media_artifact_id", "media_key"}
)
_PUBLISH_REPLAY_ALLOWED_KEYS = frozenset(
    {
        "action",
        "version_id",
        "session_id",
        "confirm",
        "preview_digest",
        "media_artifact_id",
        "media_key",
    }
)
_WITHDRAW_REPLAY_ALLOWED_KEYS = frozenset({"action", "replay_id"})

ALLOWED_REPLAY_MEDIA_CONTENT_TYPES: Mapping[str, str] = MappingProxyType(
    {
        "video/mp4": "mp4",
        "video/webm": "webm",
        "video/quicktime": "mov",
        "video/x-matroska": "mkv",
    }
)
_ALLOWED_REPLAY_MEDIA_KINDS = frozenset({"video", "recording_video"})
_CUA_INDICATORS = frozenset({"browser", "desktop", "computer", "cua", "screen"})


class EvidenceAction(StrEnum):
    PUBLISH_EVAL_CARD = "publish_eval_card"
    WITHDRAW_EVAL_CARD = "withdraw_eval_card"
    PREVIEW_REPLAY = "preview_replay"
    PUBLISH_REPLAY = "publish_replay"
    WITHDRAW_REPLAY = "withdraw_replay"


class CoverageStatus(StrEnum):
    COMPLETE = "complete"
    INCOMPLETE = "incomplete"


class PublicExposure(StrEnum):
    HELD_OUT_PRIVATE = "held_out_private"
    PUBLIC_UPSTREAM = "public_upstream"


class SecretFindingRule(StrEnum):
    MASKED_SECRET = "masked_secret"
    SECRET_CONTENT_PATTERN = "secret_content_pattern"
    HUB_TOKEN = "hub_token"


class EvidenceErrorCode(StrEnum):
    INVALID_ACTION = "invalid_action"
    INVALID_REQUEST = "invalid_request"
    CLIENT_CARD_FORBIDDEN = "client_card_forbidden"
    VERSION_NOT_FOUND = "version_not_found"
    PUBLISHER_INACTIVE = "publisher_inactive"
    ENTRY_NOT_PUBLISHABLE = "entry_not_publishable"
    VERSION_YANKED = "version_yanked"
    EVALUATION_NOT_FOUND = "evaluation_not_found"
    EVALUATION_NOT_COMPLETED = "evaluation_not_completed"
    DIGEST_MISMATCH = "digest_mismatch"
    UNKNOWN_WEIGHTED_REWARD = "unknown_weighted_reward"
    WEIGHTED_REWARD_CONFLICT = "weighted_reward_conflict"
    BASELINE_NOT_FOUND = "baseline_not_found"
    BASELINE_INCOMPATIBLE = "baseline_incompatible"
    NO_PAIRED_TRIALS = "no_paired_trials"
    CARD_NOT_FOUND = "card_not_found"
    SESSION_NOT_FOUND = "session_not_found"
    SESSION_NOT_ELIGIBLE = "session_not_eligible"
    REPLAY_TOO_LARGE = "replay_too_large"
    REPLAY_SECRETS_FOUND = "replay_secrets_found"
    REPLAY_CONFIRM_REQUIRED = "replay_confirm_required"
    PREVIEW_DIGEST_MISMATCH = "preview_digest_mismatch"
    MEDIA_NOT_ALLOWED = "media_not_allowed"
    MEDIA_LIVE_SITE_FORBIDDEN = "media_live_site_forbidden"
    MEDIA_NOT_FOUND = "media_not_found"
    REPLAY_NOT_FOUND = "replay_not_found"
    FORBIDDEN = "forbidden"
    ORG_API_KEY_FORBIDDEN = "org_api_key_forbidden"


class EvidenceError(Exception):
    """Domain error raised by evidence services and rendered as an HTTP error envelope."""

    def __init__(
        self,
        code: EvidenceErrorCode,
        message: str,
        *,
        status_code: int = 400,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = dict(details) if details is not None else {}


@dataclass(frozen=True)
class TrialOutcome:
    task: str
    trial_index: int
    reward: float | None
    ungraded_code: str


@dataclass(frozen=True)
class EvaluationTrialSummary:
    outcomes: tuple[TrialOutcome, ...]
    planned: int
    graded: int
    ungraded_counts: Mapping[str, int]
    reward_definition: str
    weighted_reward_definition: str


@dataclass(frozen=True)
class ValidatedReplayMedia:
    artifact: HostedHarnessArtifact
    content_type: str
    extension: str
    sha256: str
    body: bytes


def _format_datetime(value: datetime) -> str:
    utc_value = (
        value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)
    )
    return utc_value.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_uuid(value: Any, *, field_name: str) -> uuid.UUID:
    if not isinstance(value, str) or not value.strip():
        raise EvidenceError(
            EvidenceErrorCode.INVALID_REQUEST,
            f"{field_name} must be a valid UUID string.",
        )
    try:
        return uuid.UUID(value.strip())
    except ValueError as exc:
        raise EvidenceError(
            EvidenceErrorCode.INVALID_REQUEST,
            f"{field_name} must be a valid UUID string.",
        ) from exc


def _require_allowed_keys(
    payload: Mapping[str, Any],
    allowed_keys: frozenset[str],
    *,
    forbidden_client_keys: frozenset[str] = frozenset(),
) -> None:
    keys = set(payload.keys())
    forbidden_hits = sorted(keys & forbidden_client_keys)
    if forbidden_hits:
        raise EvidenceError(
            EvidenceErrorCode.CLIENT_CARD_FORBIDDEN,
            "Eval cards are computed strictly on the server from verified evaluation rows.",
            details={"rejected_fields": forbidden_hits},
        )
    unknown_keys = sorted(keys - allowed_keys)
    if unknown_keys:
        raise EvidenceError(
            EvidenceErrorCode.INVALID_REQUEST,
            f"Unexpected request fields: {', '.join(unknown_keys)}.",
        )


def _safe_https_url(raw_url: Any) -> str | None:
    if not isinstance(raw_url, str):
        return None
    cleaned = raw_url.strip()
    if not cleaned or len(cleaned) > 1024:
        return None
    if "\\" in cleaned or any(
        ord(char) <= 0x20 or ord(char) == 0x7F for char in cleaned
    ):
        return None
    parsed = urlsplit(cleaned)
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    return cleaned


def _require_org_admin_and_publisher(
    user: Any,
    *,
    publisher: Publisher,
    source_org_id: uuid.UUID | None,
    bound_org_id: Any = None,
    hub_token_publisher_id: uuid.UUID | None = None,
    allow_maintainer_without_source_org: bool = False,
) -> None:
    if hub_token_publisher_id is not None and hub_token_publisher_id != publisher.pk:
        raise EvidenceError(
            EvidenceErrorCode.FORBIDDEN,
            "This Hub token belongs to another publisher.",
            status_code=403,
        )

    maintainer = is_maintainer(user, bound_org_id=bound_org_id)
    acts_for_publisher = can_act_for_publisher(
        user, publisher, bound_org_id=bound_org_id
    )
    if not (acts_for_publisher or maintainer):
        raise EvidenceError(
            EvidenceErrorCode.FORBIDDEN,
            "Caller must be an organization Admin authorized for this publisher.",
            status_code=403,
        )

    if source_org_id is not None:
        if allow_maintainer_without_source_org and maintainer:
            return
        if org_level(user, source_org_id, bound_org_id=bound_org_id) < Level.ADMIN:
            raise EvidenceError(
                EvidenceErrorCode.FORBIDDEN,
                "Publishing or withdrawing evidence requires organization Admin permissions.",
                status_code=403,
            )
    elif not maintainer and publisher.owner_org_id is not None:
        if (
            org_level(user, publisher.owner_org_id, bound_org_id=bound_org_id)
            < Level.ADMIN
        ):
            raise EvidenceError(
                EvidenceErrorCode.FORBIDDEN,
                "Organization Admin permissions are required for this action.",
                status_code=403,
            )


def _load_version(version_id: uuid.UUID) -> EnvHubVersion:
    version = (
        EnvHubVersion.no_workspace_objects.select_related(
            "entry",
            "entry__publisher",
            "environment_release",
            "suite_release",
        )
        .filter(id=version_id, deleted=False, entry__deleted=False)
        .first()
    )
    if version is None:
        raise EvidenceError(
            EvidenceErrorCode.VERSION_NOT_FOUND,
            "Target Environment Hub version was not found.",
            status_code=404,
        )
    return version


def _require_publishable_version(
    version: EnvHubVersion,
    *,
    source_org_id: uuid.UUID,
) -> None:
    entry = version.entry
    publisher = entry.publisher
    if (
        publisher.deleted
        or publisher.suspended_at is not None
        or publisher.erased_at is not None
    ):
        raise EvidenceError(
            EvidenceErrorCode.PUBLISHER_INACTIVE,
            "Evidence cannot be published for a suspended, erased, or deleted publisher.",
            status_code=403,
        )
    if entry.status in {EnvHubEntryStatus.REMOVED, EnvHubEntryStatus.QUARANTINED}:
        raise EvidenceError(
            EvidenceErrorCode.ENTRY_NOT_PUBLISHABLE,
            "Evidence cannot be published for a removed or quarantined entry.",
            status_code=403,
        )
    if version.yanked_at is not None:
        raise EvidenceError(
            EvidenceErrorCode.VERSION_YANKED,
            "Evidence cannot be published for a yanked environment version.",
            status_code=400,
        )
    if (
        entry.visibility == EnvHubVisibility.PRIVATE
        and entry.owner_org_id != source_org_id
    ):
        raise EvidenceError(
            EvidenceErrorCode.FORBIDDEN,
            "Private environment entries only accept evidence from their owning organization.",
            status_code=403,
        )


def _version_digests(version: EnvHubVersion) -> tuple[str, str]:
    environment_digest = (version.environment_digest or "").strip()
    if not environment_digest and version.environment_release_id is not None:
        environment_release = version.environment_release
        if environment_release is not None and not environment_release.deleted:
            environment_digest = (environment_release.digest or "").strip()

    suite_digest = (version.suite_digest or "").strip()
    if not suite_digest and version.suite_release_id is not None:
        suite_release = version.suite_release
        if suite_release is not None and not suite_release.deleted:
            suite_digest = (suite_release.digest or "").strip()

    return environment_digest, suite_digest


def _resolve_record_digests(
    *,
    release_payload: Any,
    environment_release: Any,
    suite_release: Any,
) -> tuple[str, str]:
    release_map = release_payload if isinstance(release_payload, Mapping) else {}
    env_block = release_map.get("environment")
    suite_block = release_map.get("suite")

    json_env_digest = (
        str(env_block.get("digest") or "").strip()
        if isinstance(env_block, Mapping)
        else ""
    )
    json_suite_digest = (
        str(suite_block.get("digest") or "").strip()
        if isinstance(suite_block, Mapping)
        else ""
    )

    fk_env_digest = (
        (environment_release.digest or "").strip()
        if environment_release is not None and not environment_release.deleted
        else ""
    )
    fk_suite_digest = (
        (suite_release.digest or "").strip()
        if suite_release is not None and not suite_release.deleted
        else ""
    )

    if json_env_digest and fk_env_digest and json_env_digest != fk_env_digest:
        raise EvidenceError(
            EvidenceErrorCode.DIGEST_MISMATCH,
            "Record environment release digest is inconsistent.",
        )
    if json_suite_digest and fk_suite_digest and json_suite_digest != fk_suite_digest:
        raise EvidenceError(
            EvidenceErrorCode.DIGEST_MISMATCH,
            "Record suite release digest is inconsistent.",
        )

    return (
        json_env_digest or fk_env_digest,
        json_suite_digest or fk_suite_digest,
    )


def _assert_digests_match(
    *,
    version_env_digest: str,
    version_suite_digest: str,
    record_env_digest: str,
    record_suite_digest: str,
) -> None:
    if not version_suite_digest or not record_suite_digest:
        raise EvidenceError(
            EvidenceErrorCode.DIGEST_MISMATCH,
            "Both version and evidence source must carry a sealed suite digest.",
        )
    if record_suite_digest != version_suite_digest:
        raise EvidenceError(
            EvidenceErrorCode.DIGEST_MISMATCH,
            "Evidence suite digest does not match the target Environment Hub version.",
        )
    if version_env_digest and record_env_digest != version_env_digest:
        raise EvidenceError(
            EvidenceErrorCode.DIGEST_MISMATCH,
            "Evidence environment digest does not match the target Environment Hub version.",
        )


def _percentile(sorted_values: Sequence[float], quantile: float) -> float:
    position = quantile * (len(sorted_values) - 1)
    lower_index = int(math.floor(position))
    upper_index = int(math.ceil(position))
    if lower_index == upper_index:
        return sorted_values[lower_index]
    weight = position - lower_index
    return (
        sorted_values[lower_index] * (1.0 - weight)
        + sorted_values[upper_index] * weight
    )


def bootstrap_mean_ci95(
    values: Sequence[float],
    *,
    seed: int = BOOTSTRAP_SEED,
    samples: int = BOOTSTRAP_SAMPLES,
) -> tuple[float, float, float]:
    """Deterministic percentile bootstrap 95% confidence interval for the sample mean."""
    if not values:
        raise ValueError("bootstrap_mean_ci95 requires at least one finite value")
    numeric = [float(value) for value in values]
    count = len(numeric)
    point_mean = math.fsum(numeric) / count
    if count == 1:
        rounded = round(point_mean, 4)
        return rounded, rounded, rounded

    rng = random.Random(seed)
    choices = rng.choices
    inv_count = 1.0 / count
    boot_means = [sum(choices(numeric, k=count)) * inv_count for _ in range(samples)]
    boot_means.sort()
    ci_low = _percentile(boot_means, 0.025)
    ci_high = _percentile(boot_means, 0.975)
    return round(point_mean, 4), round(ci_low, 4), round(ci_high, 4)


def _is_complete_coverage(*, graded: int, planned: int) -> bool:
    return planned > 0 and graded * 10 >= planned * 9


def _resolve_reward_definitions(
    evaluation: RlEvaluation,
    trial_rows: Sequence[RlEvaluationTrial],
) -> tuple[str, str]:
    reward_definition = (
        REWARD_DEFINITION
        if evaluation.mode == RlEvaluation.Mode.HOSTED_AGENT
        else rl_sessions.REWARD_VERSION
    )
    if reward_definition.startswith(_WEIGHTED_REWARD_PREFIX):
        reward_definition = ""

    weighted_values: set[str] = set()
    for trial in trial_rows:
        session = trial.session if trial.session_id is not None else None
        if session is not None and not session.deleted:
            raw_weighted = (session.weighted_reward or "").strip()
            if raw_weighted:
                weighted_values.add(raw_weighted)

    if not weighted_values and evaluation.training_run_id is not None:
        training_weighted = (
            RlSession.no_workspace_objects.filter(
                training_run_id=evaluation.training_run_id,
                deleted=False,
            )
            .exclude(weighted_reward="")
            .values_list("weighted_reward", flat=True)
            .distinct()
        )
        for raw_weighted in training_weighted:
            cleaned = (raw_weighted or "").strip()
            if cleaned:
                weighted_values.add(cleaned)

    if len(weighted_values) > 1:
        raise EvidenceError(
            EvidenceErrorCode.WEIGHTED_REWARD_CONFLICT,
            "Evaluation links sessions with conflicting weighted reward definitions.",
        )
    if len(weighted_values) == 1:
        weighted_definition = next(iter(weighted_values))
        if weighted_definition not in KNOWN_WEIGHTED_REWARDS:
            raise EvidenceError(
                EvidenceErrorCode.UNKNOWN_WEIGHTED_REWARD,
                f"Unknown weighted reward definition: {weighted_definition!r}.",
            )
    else:
        weighted_definition = ""

    return reward_definition, weighted_definition


def _extract_evaluation_trials(evaluation: RlEvaluation) -> EvaluationTrialSummary:
    trial_rows = list(
        evaluation.trial_rows.select_related("session")
        .filter(deleted=False)
        .order_by("task", "trial_index")
    )
    reward_definition, weighted_reward_definition = _resolve_reward_definitions(
        evaluation, trial_rows
    )

    outcomes: list[TrialOutcome] = []
    ungraded_counts: dict[str, int] = {}
    harnesses = [
        str(item).strip() for item in (evaluation.harnesses or []) if str(item).strip()
    ]
    per_task_trials = (
        int(evaluation.trials or 0) * max(1, len(harnesses))
        if evaluation.mode == RlEvaluation.Mode.HOSTED_AGENT
        else int(evaluation.trials or 0)
    )
    left_out_unservable = 0

    if trial_rows:
        for row in trial_rows:
            if (
                row.state == RlEvaluationTrial.State.GRADED
                and row.reward is not None
                and math.isfinite(row.reward)
            ):
                outcomes.append(
                    TrialOutcome(
                        task=row.task,
                        trial_index=int(row.trial_index),
                        reward=float(row.reward),
                        ungraded_code="",
                    )
                )
            else:
                code = (row.ungraded_code or "").strip() or "not_graded"
                outcomes.append(
                    TrialOutcome(
                        task=row.task,
                        trial_index=int(row.trial_index),
                        reward=None,
                        ungraded_code=code,
                    )
                )
                ungraded_counts[code] = ungraded_counts.get(code, 0) + 1
    elif (
        evaluation.mode == RlEvaluation.Mode.HOSTED_AGENT
        and evaluation.run_id is not None
    ):
        run = evaluation.run
        assert run is not None
        played_tasks: set[str] = set()
        executions = (
            run.scenario_executions.select_related(
                "source_scenario",
                "receipt",
                "call_execution",
            )
            .filter(deleted=False)
            .order_by("source_scenario__scenario_key", "trial_index")
        )
        for execution in executions:
            task_key = execution.source_scenario.scenario_key
            trial_index = int(execution.trial_index)
            played_tasks.add(task_key)
            try:
                receipt = execution.receipt
            except HostedHarnessReceipt.DoesNotExist:
                receipt = None
            if receipt is None:
                code = (
                    "canceled"
                    if run.state == HostedHarnessJob.State.CANCELED
                    else "not_graded"
                )
                outcomes.append(
                    TrialOutcome(
                        task=task_key,
                        trial_index=trial_index,
                        reward=None,
                        ungraded_code=code,
                    )
                )
                ungraded_counts[code] = ungraded_counts.get(code, 0) + 1
                continue

            body = receipt.body if isinstance(receipt.body, Mapping) else {}
            failure = body.get("failure")
            failure_domain = (
                failure.get("domain") if isinstance(failure, Mapping) else None
            )
            if failure_domain in PLATFORM_FAILURE_DOMAINS:
                outcomes.append(
                    TrialOutcome(
                        task=task_key,
                        trial_index=trial_index,
                        reward=None,
                        ungraded_code="sandbox_failed",
                    )
                )
                ungraded_counts["sandbox_failed"] = (
                    ungraded_counts.get("sandbox_failed", 0) + 1
                )
                continue

            call_metadata = getattr(execution.call_execution, "call_metadata", None)
            reward_value, reward_code = rl_runs.receipt_reward(
                receipt,
                run=run,
                call_metadata=call_metadata,
            )
            if reward_value is not None and math.isfinite(reward_value):
                outcomes.append(
                    TrialOutcome(
                        task=task_key,
                        trial_index=trial_index,
                        reward=float(reward_value),
                        ungraded_code="",
                    )
                )
            else:
                resolved_code = (reward_code or "").strip() or "not_graded"
                outcomes.append(
                    TrialOutcome(
                        task=task_key,
                        trial_index=trial_index,
                        reward=None,
                        ungraded_code=resolved_code,
                    )
                )
                ungraded_counts[resolved_code] = (
                    ungraded_counts.get(resolved_code, 0) + 1
                )

        left_out_unservable = (
            max(0, int(evaluation.test_tasks or 0) - len(played_tasks))
            * per_task_trials
        )
        if left_out_unservable > 0:
            ungraded_counts["task_unservable"] = (
                ungraded_counts.get("task_unservable", 0) + left_out_unservable
            )

    computed_total = int(evaluation.test_tasks or 0) * per_task_trials
    planned = max(
        int(evaluation.total or 0),
        computed_total,
        len(outcomes) + left_out_unservable,
    )
    graded = sum(1 for item in outcomes if item.reward is not None)
    accounted = len(outcomes) + left_out_unservable
    if planned > accounted:
        missing = planned - accounted
        ungraded_counts["not_graded"] = ungraded_counts.get("not_graded", 0) + missing

    sorted_ungraded = {
        key: count for key, count in sorted(ungraded_counts.items()) if count > 0
    }
    return EvaluationTrialSummary(
        outcomes=tuple(outcomes),
        planned=planned,
        graded=graded,
        ungraded_counts=sorted_ungraded,
        reward_definition=reward_definition,
        weighted_reward_definition=weighted_reward_definition,
    )


def _scan_text_for_secrets(
    path: str,
    text: str,
    findings: set[tuple[str, str]],
) -> None:
    if not text:
        return
    _, marks = call_evidence._masked(text)
    if marks:
        findings.add((path, SecretFindingRule.MASKED_SECRET.value))
    for pattern in SECRET_CONTENT_STR_PATTERNS:
        if pattern.search(text):
            findings.add((path, SecretFindingRule.SECRET_CONTENT_PATTERN.value))
            break
    if HUB_TOKEN_CONTENT_PATTERN.search(text):
        findings.add((path, SecretFindingRule.HUB_TOKEN.value))


def _scan_value_for_secrets(
    value: Any,
    path: str,
    findings: set[tuple[str, str]],
) -> None:
    if isinstance(value, str):
        _scan_text_for_secrets(path, value, findings)
        return
    if isinstance(value, Mapping):
        for raw_key, item in value.items():
            key = str(raw_key)
            child_path = f"{path}.{key}" if path else key
            if call_evidence._names_a_secret(key) or key.lower() == "headers":
                if item not in (None, "", [], {}):
                    findings.add((child_path, SecretFindingRule.MASKED_SECRET.value))
            _scan_value_for_secrets(item, child_path, findings)
        return
    if isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _scan_value_for_secrets(item, f"{path}[{idx}]", findings)


def scan_for_secrets(payload: Any) -> list[dict[str, str]]:
    """Scan a JSON-like payload for secrets without ever returning raw secret text."""
    findings: set[tuple[str, str]] = set()
    _scan_value_for_secrets(payload, "", findings)
    _, top_marks = call_evidence._masked(payload)
    if top_marks and not findings:
        findings.add(("<root>", SecretFindingRule.MASKED_SECRET.value))
    return [{"path": path or "<root>", "rule": rule} for path, rule in sorted(findings)]


def _redact_secrets_deep(value: Any) -> Any:
    masked = call_evidence.masked_secrets(value)
    return _redact_extra_patterns(masked)


def _redact_extra_patterns(value: Any) -> Any:
    if isinstance(value, str):
        redacted = HUB_TOKEN_CONTENT_PATTERN.sub(_REDACTED_MARKER, value)
        for pattern in SECRET_CONTENT_STR_PATTERNS:
            redacted = pattern.sub(_REDACTED_MARKER, redacted)
        return redacted
    if isinstance(value, Mapping):
        return {str(k): _redact_extra_patterns(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_extra_patterns(item) for item in value]
    return value


def _validate_eval_card_metadata(
    *,
    payload: Mapping[str, Any],
    evaluation: RlEvaluation,
    publisher: Publisher,
) -> tuple[str, list[str], dict[str, str]]:
    raw_model_label = payload.get("model_label")
    if raw_model_label is None:
        raw_model_label = evaluation.policy_model
    if not isinstance(raw_model_label, str) or not raw_model_label.strip():
        raise EvidenceError(
            EvidenceErrorCode.INVALID_REQUEST,
            "model_label must be a non-empty string.",
        )
    model_label = raw_model_label.strip()
    if len(model_label) > _MAX_MODEL_LABEL_CHARS:
        raise EvidenceError(
            EvidenceErrorCode.INVALID_REQUEST,
            f"model_label must be at most {_MAX_MODEL_LABEL_CHARS} characters.",
        )

    raw_authors = payload.get("authors")
    if raw_authors is None:
        authors = [publisher.display_name or publisher.handle]
    else:
        if not isinstance(raw_authors, list) or not raw_authors:
            raise EvidenceError(
                EvidenceErrorCode.INVALID_REQUEST,
                "authors must be a non-empty list of strings.",
            )
        if len(raw_authors) > _MAX_AUTHORS:
            raise EvidenceError(
                EvidenceErrorCode.INVALID_REQUEST,
                f"authors must contain at most {_MAX_AUTHORS} entries.",
            )
        authors = []
        for author in raw_authors:
            if (
                not isinstance(author, str)
                or not author.strip()
                or len(author.strip()) > _MAX_AUTHOR_CHARS
            ):
                raise EvidenceError(
                    EvidenceErrorCode.INVALID_REQUEST,
                    f"Each author must be a non-empty string up to {_MAX_AUTHOR_CHARS} characters.",
                )
            authors.append(author.strip())

    raw_links = payload.get("links")
    links: dict[str, str] = {}
    if raw_links is not None:
        if not isinstance(raw_links, Mapping) or len(raw_links) > _MAX_LINKS:
            raise EvidenceError(
                EvidenceErrorCode.INVALID_REQUEST,
                f"links must be an object with at most {_MAX_LINKS} HTTPS URLs.",
            )
        for key, raw_url in raw_links.items():
            if not isinstance(key, str) or not key.strip() or len(key.strip()) > 64:
                raise EvidenceError(
                    EvidenceErrorCode.INVALID_REQUEST,
                    "Link keys must be non-empty strings up to 64 characters.",
                )
            safe_url = _safe_https_url(raw_url)
            if safe_url is None:
                raise EvidenceError(
                    EvidenceErrorCode.INVALID_REQUEST,
                    f"Link {key!r} must be a valid https:// URL.",
                )
            links[key.strip()] = safe_url

    if scan_for_secrets(
        {"model_label": model_label, "authors": authors, "links": links}
    ):
        raise EvidenceError(
            EvidenceErrorCode.INVALID_REQUEST,
            "Card metadata must not contain credentials or tokens.",
        )

    return model_label, authors, links


def _resolve_verifier_id(version: EnvHubVersion, suite_digest: str) -> str:
    if version.suite_release_id is not None and version.suite_release is not None:
        manifest = version.suite_release.manifest
        if isinstance(manifest, Mapping):
            raw_verifier = manifest.get("verifier_id")
            if (
                isinstance(raw_verifier, str)
                and raw_verifier.strip()
                and not scan_for_secrets(raw_verifier)
            ):
                return raw_verifier.strip()
    return suite_digest


def _compute_paired_baseline(
    *,
    version: EnvHubVersion,
    version_env_digest: str,
    version_suite_digest: str,
    candidate_summary: EvaluationTrialSummary,
    baseline_card_id: uuid.UUID,
) -> tuple[EnvHubEvalCard, float, float, float, dict[str, Any]]:
    baseline_card = (
        EnvHubEvalCard.no_workspace_objects.select_related(
            "evaluation",
            "evaluation__environment_release",
            "evaluation__suite_release",
            "evaluation__run",
        )
        .filter(
            id=baseline_card_id,
            version_id=version.id,
            published_at__isnull=False,
            withdrawn_at__isnull=True,
            deleted=False,
        )
        .first()
    )
    if baseline_card is None:
        raise EvidenceError(
            EvidenceErrorCode.BASELINE_NOT_FOUND,
            "Published baseline eval card was not found on this environment version.",
            status_code=404,
        )
    baseline_eval = baseline_card.evaluation
    if baseline_eval is None or baseline_eval.deleted:
        raise EvidenceError(
            EvidenceErrorCode.BASELINE_INCOMPATIBLE,
            "Baseline eval card is not backed by a verified evaluation.",
        )
    if baseline_eval.state != RlEvaluation.State.COMPLETED:
        raise EvidenceError(
            EvidenceErrorCode.BASELINE_INCOMPATIBLE,
            "Baseline evaluation is not completed.",
        )

    base_env_digest, base_suite_digest = _resolve_record_digests(
        release_payload=baseline_eval.release,
        environment_release=baseline_eval.environment_release,
        suite_release=baseline_eval.suite_release,
    )
    if base_suite_digest != version_suite_digest:
        raise EvidenceError(
            EvidenceErrorCode.BASELINE_INCOMPATIBLE,
            "Baseline suite digest does not match candidate suite digest.",
        )
    if version_env_digest and base_env_digest != version_env_digest:
        raise EvidenceError(
            EvidenceErrorCode.BASELINE_INCOMPATIBLE,
            "Baseline environment digest does not match candidate environment digest.",
        )

    base_summary = _extract_evaluation_trials(baseline_eval)
    base_doc_prov = (
        baseline_card.document.get("provenance")
        if isinstance(baseline_card.document, Mapping)
        else None
    )
    if isinstance(base_doc_prov, Mapping):
        base_reward_def = str(
            base_doc_prov.get("reward_definition") or base_summary.reward_definition
        )
        base_weighted_def = str(
            base_doc_prov.get("weighted_reward_definition")
            if "weighted_reward_definition" in base_doc_prov
            else base_summary.weighted_reward_definition
        )
    else:
        base_reward_def = base_summary.reward_definition
        base_weighted_def = base_summary.weighted_reward_definition

    if (
        candidate_summary.reward_definition != base_reward_def
        or candidate_summary.weighted_reward_definition != base_weighted_def
    ):
        raise EvidenceError(
            EvidenceErrorCode.BASELINE_INCOMPATIBLE,
            "Baseline and candidate evaluations must share the exact same reward and weighted reward definitions.",
        )

    base_by_pair = {
        (outcome.task, outcome.trial_index): outcome.reward
        for outcome in base_summary.outcomes
        if outcome.reward is not None
    }
    candidate_by_pair = {
        (outcome.task, outcome.trial_index): outcome.reward
        for outcome in candidate_summary.outcomes
        if outcome.reward is not None
    }
    common_pairs = sorted(set(base_by_pair) & set(candidate_by_pair))
    if not common_pairs:
        raise EvidenceError(
            EvidenceErrorCode.NO_PAIRED_TRIALS,
            "Baseline and candidate evaluations share no graded (task, trial_index) pairs.",
        )

    diffs = [candidate_by_pair[pair] - base_by_pair[pair] for pair in common_pairs]
    delta, delta_low, delta_high = bootstrap_mean_ci95(
        diffs, seed=BOOTSTRAP_SEED, samples=BOOTSTRAP_SAMPLES
    )
    baseline_entry = {
        "card_id": str(baseline_card.id),
        "model": baseline_card.model_label,
        "paired_trials": len(common_pairs),
        "mean": baseline_card.mean,
        "delta": delta,
        "delta_ci95": [delta_low, delta_high],
    }
    return baseline_card, delta, delta_low, delta_high, baseline_entry


def build_eval_card_document(
    *,
    version: EnvHubVersion,
    evaluation: RlEvaluation,
    summary: EvaluationTrialSummary,
    model_label: str,
    authors: Sequence[str],
    links: Mapping[str, str],
    environment_digest: str,
    suite_digest: str,
    mean: float | None,
    ci95_low: float | None,
    ci95_high: float | None,
    baselines: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Assemble the closed `futureagi.eval-card.v1` JSON document from verified rows."""
    publisher = version.entry.publisher
    entry = version.entry
    harnesses = [
        str(item).strip() for item in (evaluation.harnesses or []) if str(item).strip()
    ]
    harness_text = ", ".join(harnesses)
    grading_text = (
        f"{summary.reward_definition} + {summary.weighted_reward_definition}"
        if summary.weighted_reward_definition
        else summary.reward_definition
    )

    coverage_rate = (
        round(summary.graded / summary.planned, 4) if summary.planned > 0 else 0.0
    )
    complete = _is_complete_coverage(graded=summary.graded, planned=summary.planned)
    coverage_status = (
        CoverageStatus.COMPLETE.value if complete else CoverageStatus.INCOMPLETE.value
    )
    public_exposure = (
        PublicExposure.PUBLIC_UPSTREAM.value
        if version.answer_exposure == EnvHubAnswerExposure.PUBLIC_UPSTREAM
        else PublicExposure.HELD_OUT_PRIVATE.value
    )
    card_date = (
        (evaluation.ended_at or timezone.now()).astimezone(UTC).strftime("%Y-%m-%d")
    )

    model_row = {
        "name": model_label,
        "runs": summary.graded,
        "mean": mean,
        "ci95": (
            [ci95_low, ci95_high]
            if mean is not None and ci95_low is not None and ci95_high is not None
            else None
        ),
    }
    provenance = {
        "environment_digest": environment_digest,
        "suite_digest": suite_digest,
        "reward_definition": summary.reward_definition,
        "weighted_reward_definition": summary.weighted_reward_definition,
        "verifier_id": _resolve_verifier_id(version, suite_digest),
        "public_exposure": public_exposure,
        "seeds": [BOOTSTRAP_SEED],
    }
    coverage = {
        "planned": summary.planned,
        "graded": summary.graded,
        "coverage_rate": coverage_rate,
        "complete": complete,
        "status": coverage_status,
        "ungraded": dict(summary.ungraded_counts),
    }

    document = {
        "schema_version": EVAL_CARD_SCHEMA_VERSION,
        "env": f"@{publisher.handle}/{entry.name}",
        "version": str(version.version),
        "authors": list(authors),
        "framework": "futureagi-platform",
        "tasks": {
            "split": "test",
            "test_tasks": int(evaluation.test_tasks),
            "trials_per_task": int(evaluation.trials),
            "planned_trials": summary.planned,
        },
        "harness": harness_text,
        "grading": grading_text,
        "baselines": [dict(item) for item in baselines],
        "models": [model_row],
        "links": dict(links),
        "date": card_date,
        "provenance": provenance,
        "coverage": coverage,
    }
    return document


def publish_eval_card(
    *,
    user: Any,
    payload: Mapping[str, Any],
    bound_org_id: Any = None,
    hub_token_publisher_id: uuid.UUID | None = None,
) -> EnvHubEvalCard:
    """Build and publish a server-verified `EnvHubEvalCard` from `RlEvaluation` rows."""
    _require_allowed_keys(
        payload,
        _PUBLISH_EVAL_CARD_ALLOWED_KEYS,
        forbidden_client_keys=_FORBIDDEN_EVAL_CARD_CLIENT_KEYS,
    )
    version_id = _parse_uuid(payload.get("version_id"), field_name="version_id")
    evaluation_id = _parse_uuid(
        payload.get("evaluation_id"), field_name="evaluation_id"
    )
    baseline_card_id = (
        _parse_uuid(payload.get("baseline_card_id"), field_name="baseline_card_id")
        if payload.get("baseline_card_id") is not None
        else None
    )

    version = _load_version(version_id)
    evaluation = (
        RlEvaluation.no_workspace_objects.select_related(
            "organization",
            "environment_release",
            "suite_release",
            "run",
            "training_run",
        )
        .filter(id=evaluation_id, deleted=False)
        .first()
    )
    if evaluation is None:
        raise EvidenceError(
            EvidenceErrorCode.EVALUATION_NOT_FOUND,
            "Target evaluation was not found.",
            status_code=404,
        )

    _require_org_admin_and_publisher(
        user,
        publisher=version.entry.publisher,
        source_org_id=evaluation.organization_id,
        bound_org_id=bound_org_id,
        hub_token_publisher_id=hub_token_publisher_id,
    )
    _require_publishable_version(
        version,
        source_org_id=evaluation.organization_id,
    )

    if evaluation.state != RlEvaluation.State.COMPLETED:
        raise EvidenceError(
            EvidenceErrorCode.EVALUATION_NOT_COMPLETED,
            "Only COMPLETED evaluations may be published as eval cards.",
        )

    version_env_digest, version_suite_digest = _version_digests(version)
    eval_env_digest, eval_suite_digest = _resolve_record_digests(
        release_payload=evaluation.release,
        environment_release=evaluation.environment_release,
        suite_release=evaluation.suite_release,
    )
    _assert_digests_match(
        version_env_digest=version_env_digest,
        version_suite_digest=version_suite_digest,
        record_env_digest=eval_env_digest,
        record_suite_digest=eval_suite_digest,
    )

    model_label, authors, links = _validate_eval_card_metadata(
        payload=payload,
        evaluation=evaluation,
        publisher=version.entry.publisher,
    )

    summary = _extract_evaluation_trials(evaluation)
    graded_rewards = [
        outcome.reward for outcome in summary.outcomes if outcome.reward is not None
    ]
    if graded_rewards:
        mean_value, ci95_low, ci95_high = bootstrap_mean_ci95(
            graded_rewards, seed=BOOTSTRAP_SEED, samples=BOOTSTRAP_SAMPLES
        )
    else:
        mean_value, ci95_low, ci95_high = None, None, None

    baseline_card: EnvHubEvalCard | None = None
    delta: float | None = None
    delta_low: float | None = None
    delta_high: float | None = None
    baselines_doc: list[dict[str, Any]] = []

    if baseline_card_id is not None:
        baseline_card, delta, delta_low, delta_high, baseline_entry = (
            _compute_paired_baseline(
                version=version,
                version_env_digest=version_env_digest,
                version_suite_digest=version_suite_digest,
                candidate_summary=summary,
                baseline_card_id=baseline_card_id,
            )
        )
        baselines_doc.append(baseline_entry)

    document = build_eval_card_document(
        version=version,
        evaluation=evaluation,
        summary=summary,
        model_label=model_label,
        authors=authors,
        links=links,
        environment_digest=eval_env_digest or version_env_digest,
        suite_digest=version_suite_digest,
        mean=mean_value,
        ci95_low=ci95_low,
        ci95_high=ci95_high,
        baselines=baselines_doc,
    )

    return EnvHubEvalCard.no_workspace_objects.create(
        version=version,
        evaluation=evaluation,
        baseline=baseline_card,
        model_label=model_label,
        mean=mean_value,
        ci95_low=ci95_low,
        ci95_high=ci95_high,
        delta=delta,
        delta_low=delta_low,
        delta_high=delta_high,
        graded=summary.graded,
        planned=summary.planned,
        document=document,
        published_by=user,
        published_at=timezone.now(),
    )


def withdraw_eval_card(
    *,
    user: Any,
    payload: Mapping[str, Any],
    bound_org_id: Any = None,
    hub_token_publisher_id: uuid.UUID | None = None,
) -> EnvHubEvalCard:
    """Withdraw a published eval card so it disappears immediately from public reads."""
    _require_allowed_keys(payload, _WITHDRAW_EVAL_CARD_ALLOWED_KEYS)
    card_id = _parse_uuid(payload.get("card_id"), field_name="card_id")

    card = (
        EnvHubEvalCard.no_workspace_objects.select_related(
            "version",
            "version__entry",
            "version__entry__publisher",
            "evaluation",
        )
        .filter(id=card_id, deleted=False)
        .first()
    )
    if card is None:
        raise EvidenceError(
            EvidenceErrorCode.CARD_NOT_FOUND,
            "Eval card was not found.",
            status_code=404,
        )

    publisher = card.version.entry.publisher
    source_org_id = (
        card.evaluation.organization_id
        if card.evaluation_id is not None and card.evaluation is not None
        else publisher.owner_org_id
    )
    _require_org_admin_and_publisher(
        user,
        publisher=publisher,
        source_org_id=source_org_id,
        bound_org_id=bound_org_id,
        hub_token_publisher_id=hub_token_publisher_id,
        allow_maintainer_without_source_org=True,
    )

    if card.withdrawn_at is None:
        card.withdrawn_at = timezone.now()
        card.save(update_fields=["withdrawn_at", "updated_at"])
    return card


def rank_eval_cards(eval_cards: Sequence[EnvHubEvalCard]) -> list[dict[str, Any]]:
    """Group complete (>= 0.90 coverage) eval cards by (reward_definition, weighted_reward_definition)."""
    grouped: dict[tuple[str, str], list[EnvHubEvalCard]] = {}
    for card in eval_cards:
        if card.published_at is None or card.withdrawn_at is not None or card.deleted:
            continue
        if card.mean is None or not math.isfinite(card.mean):
            continue
        if not _is_complete_coverage(
            graded=int(card.graded), planned=int(card.planned)
        ):
            continue
        doc = card.document if isinstance(card.document, Mapping) else {}
        coverage = doc.get("coverage")
        if isinstance(coverage, Mapping) and coverage.get("complete") is False:
            continue
        provenance = doc.get("provenance")
        if isinstance(provenance, Mapping):
            reward_definition = str(provenance.get("reward_definition") or "")
            weighted_reward_definition = str(
                provenance.get("weighted_reward_definition") or ""
            )
        else:
            reward_definition = ""
            weighted_reward_definition = ""
        grouped.setdefault((reward_definition, weighted_reward_definition), []).append(
            card
        )

    rankings: list[dict[str, Any]] = []
    min_dt = datetime.min.replace(tzinfo=UTC)
    for reward_definition, weighted_reward_definition in sorted(grouped):
        cards = sorted(
            grouped[(reward_definition, weighted_reward_definition)],
            key=lambda item: (
                -float(item.mean if item.mean is not None else 0.0),
                -int(item.graded),
                item.published_at or min_dt,
                str(item.id),
            ),
        )
        rankings.append(
            {
                "reward_definition": reward_definition,
                "weighted_reward_definition": weighted_reward_definition,
                "entries": [
                    {
                        "rank": rank,
                        "card_id": str(card.id),
                        "model_label": card.model_label,
                        "mean": card.mean,
                        "ci95_low": card.ci95_low,
                        "ci95_high": card.ci95_high,
                        "delta": card.delta,
                        "delta_low": card.delta_low,
                        "delta_high": card.delta_high,
                        "graded": int(card.graded),
                        "planned": int(card.planned),
                    }
                    for rank, card in enumerate(cards, start=1)
                ],
            }
        )
    return rankings


# --- Replays --------------------------------------------------------------------------------


def _parse_json_value(value: Any) -> Any:
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return value
        return parsed if isinstance(parsed, (Mapping, list)) else value
    return value


def _compact_json_bytes(document: Mapping[str, Any]) -> int:
    return len(
        json.dumps(
            document,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    )


def project_replay_document(session: RlSession) -> dict[str, Any]:
    """Build an allowlisted replay document from `RlSession.moves`, bounded to 256 KiB."""
    steps: list[dict[str, Any]] = []
    if isinstance(session.first_message, str) and session.first_message:
        steps.append(
            {
                "index": len(steps),
                "role": "customer",
                "text": session.first_message,
            }
        )

    speech_tool = session.speech_tool or "say"
    raw_moves = session.moves if isinstance(session.moves, list) else []
    for raw_move in raw_moves:
        if not isinstance(raw_move, Mapping):
            continue
        tool_name = str(raw_move.get("tool") or "")
        arguments = _parse_json_value(raw_move.get("arguments"))
        output = _parse_json_value(raw_move.get("output"))

        if tool_name == speech_tool:
            agent_text = (
                arguments.get("message") if isinstance(arguments, Mapping) else None
            )
            if agent_text:
                steps.append(
                    {
                        "index": len(steps),
                        "role": "agent",
                        "text": str(agent_text),
                    }
                )
            customer_text = (
                output.get("customer")
                if isinstance(output, Mapping) and "customer" in output
                else output
            )
            if customer_text:
                steps.append(
                    {
                        "index": len(steps),
                        "role": "customer",
                        "text": str(customer_text),
                    }
                )
        elif tool_name == "end_conversation":
            agent_text = (
                arguments.get("message") if isinstance(arguments, Mapping) else None
            )
            if agent_text:
                steps.append(
                    {
                        "index": len(steps),
                        "role": "agent",
                        "text": str(agent_text),
                    }
                )
            break
        else:
            steps.append(
                {
                    "index": len(steps),
                    "role": "tool",
                    "tool": tool_name,
                    "arguments": dict(arguments)
                    if isinstance(arguments, Mapping)
                    else {},
                    "ok": bool(raw_move.get("ok")),
                    "output": output,
                    "at": str(raw_move.get("at") or ""),
                }
            )

    document = {
        "schema_version": REPLAY_SCHEMA_VERSION,
        "task_id": session.task,
        "outcome": session.outcome,
        "reward": round(float(session.reward), 4)
        if session.reward is not None
        else None,
        "steps": steps,
    }
    byte_size = _compact_json_bytes(document)
    if byte_size > MAX_REPLAY_DOCUMENT_BYTES:
        raise EvidenceError(
            EvidenceErrorCode.REPLAY_TOO_LARGE,
            f"Replay document is {byte_size} bytes; maximum is {MAX_REPLAY_DOCUMENT_BYTES} bytes (256 KiB).",
        )
    return document


def compute_replay_preview_digest(
    *,
    version_id: uuid.UUID,
    session_id: uuid.UUID,
    document: Mapping[str, Any],
    media_sha256: str = "",
    media_content_type: str = "",
) -> str:
    """Compute a deterministic SHA-256 digest binding the exact replay preview to confirm."""
    canonical = json.dumps(
        {
            "version_id": str(version_id),
            "session_id": str(session_id),
            "document": document,
            "media_sha256": media_sha256,
            "media_content_type": media_content_type,
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return f"sha256:{hashlib.sha256(canonical).hexdigest()}"


def _surface_metadata_sources(
    version: EnvHubVersion,
    job: HostedHarnessJob,
) -> tuple[list[tuple[Mapping[str, Any], bool]], bool]:
    sources: list[tuple[Mapping[str, Any], bool]] = []
    if isinstance(job.payload, Mapping):
        sources.append((job.payload, True))

    for release in (version.environment_release, version.suite_release):
        if release is None or release.deleted:
            continue
        manifest = release.manifest
        if not isinstance(manifest, Mapping):
            continue
        sources.append((manifest, False))
        nested_meta = manifest.get("metadata")
        if isinstance(nested_meta, Mapping):
            sources.append((nested_meta, False))

    modalities = {
        str(item).strip().lower()
        for item in (version.modalities or [])
        if str(item).strip()
    }
    runtime_tokens = set(
        re.split(r"[^a-z0-9]+", (version.runtime_kind or "").strip().lower())
    )
    is_cua = bool((modalities | runtime_tokens) & _CUA_INDICATORS)
    for source, is_payload in sources:
        if browser_surface.detect_surface_kind(source, is_payload=is_payload):
            is_cua = True

    return sources, is_cua


def _has_replica_surface_metadata(
    source: Mapping[str, Any], *, is_payload: bool
) -> bool:
    meta = (
        browser_surface.effective_surface_metadata(source)
        if is_payload
        else dict(source)
    )
    if meta.get("browser_local_world") is True:
        return True
    simulated_sites = meta.get("simulated_sites")
    if isinstance(simulated_sites, list) and len(simulated_sites) > 0:
        return True
    host_overrides = meta.get("browser_host_overrides")
    if isinstance(host_overrides, Mapping) and len(host_overrides) > 0:
        return True
    contract = meta.get("contract")
    if isinstance(contract, Mapping):
        surface = contract.get("surface")
        if isinstance(surface, Mapping):
            sites = surface.get("sites")
            if isinstance(sites, list) and any(
                isinstance(site, Mapping)
                and str(site.get("mode") or "simulated").strip().lower() != "live"
                for site in sites
            ):
                return True
    return False


def _enforce_cua_replica_policy(version: EnvHubVersion, job: HostedHarnessJob) -> None:
    sources, is_cua = _surface_metadata_sources(version, job)
    for source, is_payload in sources:
        if browser_surface.has_live_sites(source, is_payload=is_payload):
            raise EvidenceError(
                EvidenceErrorCode.MEDIA_LIVE_SITE_FORBIDDEN,
                "Replay video is not allowed when an environment targets live sites.",
            )
    if is_cua and not any(
        _has_replica_surface_metadata(source, is_payload=is_payload)
        for source, is_payload in sources
    ):
        raise EvidenceError(
            EvidenceErrorCode.MEDIA_LIVE_SITE_FORBIDDEN,
            "CUA replay video requires verified replica or local-world site metadata.",
        )


def _validate_replay_media(
    *,
    version: EnvHubVersion,
    session: RlSession,
    media_artifact_id: uuid.UUID | None,
    media_key: str | None,
) -> ValidatedReplayMedia | None:
    if media_artifact_id is None and media_key is None:
        return None

    if media_key is not None:
        cleaned_key = media_key.strip()
        if (
            not cleaned_key.startswith(harness_storage.TRIAL_MEDIA_PREFIX)
            or ".." in cleaned_key
            or any(ord(char) <= 0x20 or ord(char) == 0x7F for char in cleaned_key)
        ):
            raise EvidenceError(
                EvidenceErrorCode.MEDIA_NOT_ALLOWED,
                "Replay media source key must reside under harness-trial-media/.",
            )
    else:
        cleaned_key = None

    artifact: HostedHarnessArtifact | None = None
    if media_artifact_id is not None:
        artifact = (
            HostedHarnessArtifact.no_workspace_objects.select_related("job")
            .filter(id=media_artifact_id, deleted=False, job__deleted=False)
            .first()
        )
        if artifact is None or artifact.job.organization_id != session.organization_id:
            raise EvidenceError(
                EvidenceErrorCode.MEDIA_NOT_FOUND,
                "Replay media artifact was not found for this organization.",
                status_code=404,
            )
        if cleaned_key is not None and artifact.object_key != cleaned_key:
            raise EvidenceError(
                EvidenceErrorCode.INVALID_REQUEST,
                "media_artifact_id and media_key refer to different artifacts.",
            )
    elif cleaned_key is not None:
        artifact = (
            HostedHarnessArtifact.no_workspace_objects.select_related("job")
            .filter(
                object_key=cleaned_key,
                job__organization_id=session.organization_id,
                deleted=False,
                job__deleted=False,
            )
            .first()
        )
        if artifact is None:
            raise EvidenceError(
                EvidenceErrorCode.MEDIA_NOT_FOUND,
                "Replay media artifact was not found for this organization.",
                status_code=404,
            )

    assert artifact is not None
    if not artifact.object_key.startswith(harness_storage.TRIAL_MEDIA_PREFIX):
        raise EvidenceError(
            EvidenceErrorCode.MEDIA_NOT_ALLOWED,
            "Replay media artifact must reside under harness-trial-media/.",
        )
    if artifact.job.split != TaskSplit.TRAIN or artifact.job.verify_of_id is not None:
        raise EvidenceError(
            EvidenceErrorCode.MEDIA_NOT_ALLOWED,
            "Replay media must come from a non-verification train-split job.",
        )
    if (artifact.scenario_key or "").strip() != session.task:
        raise EvidenceError(
            EvidenceErrorCode.MEDIA_NOT_ALLOWED,
            "Replay media artifact must match the session's task.",
        )

    normalized_content_type = (
        (artifact.content_type or "").split(";", 1)[0].strip().lower()
    )
    extension = ALLOWED_REPLAY_MEDIA_CONTENT_TYPES.get(normalized_content_type)
    if (
        artifact.kind not in _ALLOWED_REPLAY_MEDIA_KINDS
        and not normalized_content_type.startswith("video/")
    ) or extension is None:
        raise EvidenceError(
            EvidenceErrorCode.MEDIA_NOT_ALLOWED,
            "Replay media must be a supported video artifact.",
        )

    _enforce_cua_replica_policy(version, artifact.job)

    try:
        media_bytes = harness_storage.read_private(artifact.object_key)
    except Exception as exc:
        logger.warning(
            "env_hub_replay_media_read_failed",
            artifact_id=str(artifact.id),
            error=str(exc),
        )
        raise EvidenceError(
            EvidenceErrorCode.MEDIA_NOT_FOUND,
            "Replay media object could not be read from private storage.",
            status_code=404,
        ) from exc

    if not media_bytes:
        raise EvidenceError(
            EvidenceErrorCode.MEDIA_NOT_ALLOWED,
            "Replay media object is empty.",
        )
    content_sha256 = hashlib.sha256(media_bytes).hexdigest()
    return ValidatedReplayMedia(
        artifact=artifact,
        content_type=normalized_content_type,
        extension=extension,
        sha256=content_sha256,
        body=media_bytes,
    )


def _prepare_replay(
    *,
    user: Any,
    payload: Mapping[str, Any],
    bound_org_id: Any = None,
    hub_token_publisher_id: uuid.UUID | None = None,
) -> tuple[
    EnvHubVersion,
    RlSession,
    dict[str, Any],
    list[dict[str, str]],
    str,
    ValidatedReplayMedia | None,
]:
    version_id = _parse_uuid(payload.get("version_id"), field_name="version_id")
    session_id = _parse_uuid(payload.get("session_id"), field_name="session_id")
    media_artifact_id = (
        _parse_uuid(payload.get("media_artifact_id"), field_name="media_artifact_id")
        if payload.get("media_artifact_id") is not None
        else None
    )
    raw_media_key = payload.get("media_key")
    if raw_media_key is not None and not isinstance(raw_media_key, str):
        raise EvidenceError(
            EvidenceErrorCode.INVALID_REQUEST,
            "media_key must be a string.",
        )

    version = _load_version(version_id)
    session = (
        RlSession.no_workspace_objects.select_related(
            "organization",
            "environment_release",
            "suite_release",
        )
        .filter(id=session_id, deleted=False)
        .first()
    )
    if session is None:
        raise EvidenceError(
            EvidenceErrorCode.SESSION_NOT_FOUND,
            "Target RL session was not found.",
            status_code=404,
        )

    _require_org_admin_and_publisher(
        user,
        publisher=version.entry.publisher,
        source_org_id=session.organization_id,
        bound_org_id=bound_org_id,
        hub_token_publisher_id=hub_token_publisher_id,
    )
    _require_publishable_version(
        version,
        source_org_id=session.organization_id,
    )

    if session.test_evaluation_id is not None:
        raise EvidenceError(
            EvidenceErrorCode.SESSION_NOT_ELIGIBLE,
            "Test evaluation sessions cannot be published as replays.",
        )
    if session.split != PreviewSplit.TRAIN.value:
        raise EvidenceError(
            EvidenceErrorCode.SESSION_NOT_ELIGIBLE,
            "Only train-split sessions may be published as replays.",
        )
    if not (session.task or "").strip():
        raise EvidenceError(
            EvidenceErrorCode.SESSION_NOT_ELIGIBLE,
            "Session has no task recorded.",
        )
    grading = session.grading if isinstance(session.grading, Mapping) else {}
    if (
        session.finished_at is None
        or grading.get("graded") is not True
        or session.reward is None
        or not math.isfinite(session.reward)
        or session.outcome
        not in {
            EnvHubReplayOutcome.COMPLETE.value,
            EnvHubReplayOutcome.STEP_LIMIT.value,
        }
    ):
        raise EvidenceError(
            EvidenceErrorCode.SESSION_NOT_ELIGIBLE,
            "Only finished, graded train sessions may be published as replays.",
        )

    version_env_digest, version_suite_digest = _version_digests(version)
    session_env_digest, session_suite_digest = _resolve_record_digests(
        release_payload=session.release,
        environment_release=session.environment_release,
        suite_release=session.suite_release,
    )
    _assert_digests_match(
        version_env_digest=version_env_digest,
        version_suite_digest=version_suite_digest,
        record_env_digest=session_env_digest,
        record_suite_digest=session_suite_digest,
    )

    document = project_replay_document(session)
    findings = scan_for_secrets(document)
    validated_media = _validate_replay_media(
        version=version,
        session=session,
        media_artifact_id=media_artifact_id,
        media_key=raw_media_key,
    )
    preview_digest = compute_replay_preview_digest(
        version_id=version.id,
        session_id=session.id,
        document=document,
        media_sha256=validated_media.sha256 if validated_media is not None else "",
        media_content_type=(
            validated_media.content_type if validated_media is not None else ""
        ),
    )
    return version, session, document, findings, preview_digest, validated_media


def preview_replay(
    *,
    user: Any,
    payload: Mapping[str, Any],
    bound_org_id: Any = None,
    hub_token_publisher_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Return the exact public replay copy, digest, and secret findings without any writes."""
    _require_allowed_keys(payload, _PREVIEW_REPLAY_ALLOWED_KEYS)
    version, session, document, findings, preview_digest, validated_media = (
        _prepare_replay(
            user=user,
            payload=payload,
            bound_org_id=bound_org_id,
            hub_token_publisher_id=hub_token_publisher_id,
        )
    )
    safe_preview = _redact_secrets_deep(document) if findings else document
    return {
        "action": EvidenceAction.PREVIEW_REPLAY.value,
        "version_id": str(version.id),
        "session_id": str(session.id),
        "task_id": session.task,
        "outcome": session.outcome,
        "reward": document["reward"],
        "preview": safe_preview,
        "preview_digest": preview_digest,
        "findings": findings,
        "can_publish": len(findings) == 0,
        "has_media": validated_media is not None,
    }


def publish_replay(
    *,
    user: Any,
    payload: Mapping[str, Any],
    bound_org_id: Any = None,
    hub_token_publisher_id: uuid.UUID | None = None,
) -> EnvHubReplay:
    """Confirm and publish a clean, previewed replay, copying optional video into Env Hub storage."""
    _require_allowed_keys(payload, _PUBLISH_REPLAY_ALLOWED_KEYS)
    confirm = payload.get("confirm")
    if confirm is not True:
        raise EvidenceError(
            EvidenceErrorCode.REPLAY_CONFIRM_REQUIRED,
            "Publishing a replay requires confirm=True after reviewing the preview.",
        )
    supplied_digest = payload.get("preview_digest")
    if not isinstance(supplied_digest, str) or not supplied_digest.strip():
        raise EvidenceError(
            EvidenceErrorCode.PREVIEW_DIGEST_MISMATCH,
            "A matching preview_digest from preview_replay is required.",
        )

    version, session, document, findings, expected_digest, validated_media = (
        _prepare_replay(
            user=user,
            payload=payload,
            bound_org_id=bound_org_id,
            hub_token_publisher_id=hub_token_publisher_id,
        )
    )
    if findings:
        raise EvidenceError(
            EvidenceErrorCode.REPLAY_SECRETS_FOUND,
            "Replay cannot be published while potential secrets are present.",
            details={"findings": findings},
        )
    if not hmac.compare_digest(supplied_digest.strip(), expected_digest):
        raise EvidenceError(
            EvidenceErrorCode.PREVIEW_DIGEST_MISMATCH,
            "preview_digest does not match the current replay preview.",
        )

    replay_id = uuid.uuid4()
    copied_media_key = ""
    if validated_media is not None:
        copied_media_key = (
            f"{HUB_REPLAY_MEDIA_DIR}{version.id}/{replay_id}/"
            f"{validated_media.sha256}.{validated_media.extension}"
        )
        harness_storage.put_private(
            copied_media_key,
            validated_media.body,
            validated_media.content_type,
        )

    try:
        return EnvHubReplay.no_workspace_objects.create(
            id=replay_id,
            version=version,
            session=session,
            task_id=session.task,
            outcome=session.outcome,
            reward=document["reward"],
            document=document,
            media_key=copied_media_key,
            published_by=user,
            published_at=timezone.now(),
        )
    except Exception:
        if copied_media_key:
            try:
                harness_storage.remove_private(copied_media_key)
            except Exception:
                logger.exception(
                    "env_hub_replay_media_cleanup_failed",
                    media_key=copied_media_key,
                )
        raise


def withdraw_replay(
    *,
    user: Any,
    payload: Mapping[str, Any],
    bound_org_id: Any = None,
    hub_token_publisher_id: uuid.UUID | None = None,
) -> EnvHubReplay:
    """Withdraw a published replay so it disappears immediately from public reads."""
    _require_allowed_keys(payload, _WITHDRAW_REPLAY_ALLOWED_KEYS)
    replay_id = _parse_uuid(payload.get("replay_id"), field_name="replay_id")

    replay = (
        EnvHubReplay.no_workspace_objects.select_related(
            "version",
            "version__entry",
            "version__entry__publisher",
            "session",
        )
        .filter(id=replay_id, deleted=False)
        .first()
    )
    if replay is None:
        raise EvidenceError(
            EvidenceErrorCode.REPLAY_NOT_FOUND,
            "Replay was not found.",
            status_code=404,
        )

    publisher = replay.version.entry.publisher
    source_org_id = (
        replay.session.organization_id
        if replay.session_id is not None and replay.session is not None
        else publisher.owner_org_id
    )
    _require_org_admin_and_publisher(
        user,
        publisher=publisher,
        source_org_id=source_org_id,
        bound_org_id=bound_org_id,
        hub_token_publisher_id=hub_token_publisher_id,
        allow_maintainer_without_source_org=True,
    )

    if replay.withdrawn_at is None:
        replay.withdrawn_at = timezone.now()
        replay.save(update_fields=["withdrawn_at", "updated_at"])
    return replay


# --- Public replay signed media URLs --------------------------------------------------------


def _is_hub_replay_media_key(media_key: str) -> bool:
    if not isinstance(media_key, str) or not media_key:
        return False
    if not media_key.startswith(HUB_REPLAY_MEDIA_PREFIX):
        return False
    suffix = media_key[len(HUB_REPLAY_MEDIA_PREFIX) :]
    if not suffix or ".." in media_key:
        return False
    return not any(ord(char) <= 0x20 or ord(char) == 0x7F for char in media_key)


def presign_replay_media_url(
    media_key: str,
    *,
    now: datetime | None = None,
) -> str | None:
    """Mint a bucketed signed read URL exclusively for copied `harness-releases/env-hub/` media."""
    if not _is_hub_replay_media_key(media_key):
        return None
    return presign_private_object(
        media_key,
        expires=REPLAY_MEDIA_URL_EXPIRES,
        bucket_window=REPLAY_MEDIA_URL_BUCKET_WINDOW,
        now=now,
        client=get_storage_client(),
        presigner=get_presigned_object_url,
    )


def serialize_public_replay(
    replay: EnvHubReplay,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Serialize a public replay for live API responses without exposing raw `media_key`."""
    payload = serialize_replay(replay)
    media_url = presign_replay_media_url(replay.media_key, now=now)
    if media_url is not None:
        payload["media_url"] = media_url
    return payload


# --- Action dispatch ------------------------------------------------------------------------


def dispatch_evidence_action(
    *,
    user: Any,
    payload: Any,
    bound_org_id: Any = None,
    hub_token_publisher_id: uuid.UUID | None = None,
) -> tuple[dict[str, Any], int]:
    """Dispatch a single POST /simulate/api/hub/evidence/ action and return (body, status_code)."""
    if not isinstance(payload, Mapping):
        raise EvidenceError(
            EvidenceErrorCode.INVALID_REQUEST,
            "Request body must be a JSON object.",
        )

    raw_action = payload.get("action")
    if not isinstance(raw_action, str):
        raise EvidenceError(
            EvidenceErrorCode.INVALID_ACTION,
            "action is required.",
        )
    try:
        action = EvidenceAction(raw_action.strip())
    except ValueError as exc:
        allowed = ", ".join(item.value for item in EvidenceAction)
        raise EvidenceError(
            EvidenceErrorCode.INVALID_ACTION,
            f"action must be one of: {allowed}.",
        ) from exc

    if action is EvidenceAction.PUBLISH_EVAL_CARD:
        card = publish_eval_card(
            user=user,
            payload=payload,
            bound_org_id=bound_org_id,
            hub_token_publisher_id=hub_token_publisher_id,
        )
        return (
            {
                "action": action.value,
                "eval_card": serialize_eval_card(card),
            },
            201,
        )

    if action is EvidenceAction.WITHDRAW_EVAL_CARD:
        card = withdraw_eval_card(
            user=user,
            payload=payload,
            bound_org_id=bound_org_id,
            hub_token_publisher_id=hub_token_publisher_id,
        )
        return (
            {
                "action": action.value,
                "card_id": str(card.id),
                "withdrawn_at": (
                    _format_datetime(card.withdrawn_at)
                    if card.withdrawn_at is not None
                    else None
                ),
            },
            200,
        )

    if action is EvidenceAction.PREVIEW_REPLAY:
        return (
            preview_replay(
                user=user,
                payload=payload,
                bound_org_id=bound_org_id,
                hub_token_publisher_id=hub_token_publisher_id,
            ),
            200,
        )

    if action is EvidenceAction.PUBLISH_REPLAY:
        replay = publish_replay(
            user=user,
            payload=payload,
            bound_org_id=bound_org_id,
            hub_token_publisher_id=hub_token_publisher_id,
        )
        return (
            {
                "action": action.value,
                "replay": serialize_public_replay(replay, now=timezone.now()),
            },
            201,
        )

    replay = withdraw_replay(
        user=user,
        payload=payload,
        bound_org_id=bound_org_id,
        hub_token_publisher_id=hub_token_publisher_id,
    )
    return (
        {
            "action": action.value,
            "replay_id": str(replay.id),
            "withdrawn_at": (
                _format_datetime(replay.withdrawn_at)
                if replay.withdrawn_at is not None
                else None
            ),
        },
        200,
    )


__all__ = [
    "ALLOWED_REPLAY_MEDIA_CONTENT_TYPES",
    "BOOTSTRAP_SAMPLES",
    "BOOTSTRAP_SEED",
    "CoverageStatus",
    "EVAL_CARD_COVERAGE_KEYS",
    "EVAL_CARD_MODEL_KEYS",
    "EVAL_CARD_PROVENANCE_KEYS",
    "EVAL_CARD_SCHEMA_VERSION",
    "EVAL_CARD_TOP_LEVEL_KEYS",
    "EvidenceAction",
    "EvidenceError",
    "EvidenceErrorCode",
    "HUB_REPLAY_MEDIA_DIR",
    "HUB_REPLAY_MEDIA_PREFIX",
    "HUB_TOKEN_CONTENT_PATTERN",
    "MAX_REPLAY_DOCUMENT_BYTES",
    "MIN_COMPLETE_COVERAGE",
    "PublicExposure",
    "REPLAY_DOCUMENT_KEYS",
    "REPLAY_MEDIA_URL_BUCKET_WINDOW",
    "REPLAY_MEDIA_URL_EXPIRES",
    "REPLAY_MESSAGE_STEP_KEYS",
    "REPLAY_SCHEMA_VERSION",
    "REPLAY_TOOL_STEP_KEYS",
    "SecretFindingRule",
    "bootstrap_mean_ci95",
    "build_eval_card_document",
    "compute_replay_preview_digest",
    "dispatch_evidence_action",
    "presign_replay_media_url",
    "preview_replay",
    "project_replay_document",
    "publish_eval_card",
    "publish_replay",
    "rank_eval_cards",
    "scan_for_secrets",
    "serialize_public_replay",
    "withdraw_eval_card",
    "withdraw_replay",
]
