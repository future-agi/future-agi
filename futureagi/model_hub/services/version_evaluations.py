"""Version evaluations: an external agent version on an immutable dataset version.

FA creates one ExperimentRun over every item of the pinned dataset version,
calls the registered agent endpoint once per case (A2A ``message/send`` with the
run credential as the Bearer), scores the answer with the pinned evaluators and
computes exactly one verdict per case. Everything returned or logged here is
value-free: ids, statuses, counts, verdicts, numeric scores and digests.
"""

from __future__ import annotations

import json
import logging
from datetime import timedelta
from uuid import uuid4

from django.db import IntegrityError, transaction
from django.db.models import Max, Q
from django.utils import timezone

from integrations.services.credentials import CredentialManager
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.models.version_evaluations import AgentEndpointOrigin, VersionEvaluation
from model_hub.services import experiment_run_writes as writes
from model_hub.services.http_experiment_source import (
    A2A_BODY_TEMPLATE,
    A2A_TEXT_VARIABLE,
    execute_http_row,
)
from model_hub.services.results_root_causes import (
    pinned_pass_rule,
    pinned_score_passes,
)
from model_hub.services.version_evaluation_digest import (
    evaluator_digest,
    sha256_of,
    template_content_hash,
    version_content_hash,
)
from model_hub.services.version_evaluation_origin import (
    OriginRefused,
    check_before_dial,
    require_under_origin,
)
from tfc.routers import force_primary

logger = logging.getLogger(__name__)

MIN_CREDENTIAL_SECONDS = 5 * 60
MAX_CREDENTIAL_SECONDS = 2 * 60 * 60
PAGE_SIZE = 500
# A task hard-stops at 7200s (tasks/version_evaluations.py); anything still live
# this long after it was created has lost its worker.
STUCK_SECONDS = 7200 + 300

# Fixed, value-free error codes.
NOT_FOUND = "not_found"
CONFLICT = "conflict"
NOT_TERMINAL = "not_terminal"
CREDENTIAL_EXPIRY = "credential_expiry"
DATASET_VERSION_CHANGED = "dataset_version_changed"
EVALUATOR_CHANGED = "evaluator_changed"
ENDPOINT_ORIGIN = "endpoint_origin"
SCOPE = "scope"
INVALID_REQUEST = "invalid_request"
CREDENTIAL_EXPIRED = "credential_expired"


class VersionEvaluationError(Exception):
    def __init__(self, code, status):
        super().__init__(code)
        self.code = code
        self.status = status


def _error(code, status):
    return VersionEvaluationError(code, status)


# --------------------------------------------------------------- the request


def request_digest(body):
    """Identity of a create request, credential token excluded."""
    return sha256_of(
        {
            "target": body["target"],
            "dataset": body["dataset"],
            "evaluators": body["evaluators"],
            "endpoint": body["endpoint"],
            "expiresAt": body["runCredential"]["expiresAt"].isoformat(),
        }
    )


def _pin_evaluators(evaluators, organization_id, workspace_id):
    pinned, seen = [], set()
    for entry in evaluators:
        key = (str(entry["templateId"]), entry["version"])
        if key in seen:
            raise _error(INVALID_REQUEST, 400)
        seen.add(key)
        # Scoped in the query: a template of another organization (or of another
        # workspace) is never loaded, so it resolves exactly like an unknown id.
        template = EvalTemplate.no_workspace_objects.filter(
            (
                Q(organization_id=organization_id)
                & (Q(workspace__isnull=True) | Q(workspace_id=workspace_id))
            )
            | Q(owner="system", organization__isnull=True),
            id=entry["templateId"],
            deleted=False,
        ).first()
        if template is None:
            raise _error(INVALID_REQUEST, 400)
        if getattr(template, "eval_type", None) == "external":
            raise _error(INVALID_REQUEST, 400)
        version = EvalTemplateVersion.all_objects.filter(
            eval_template=template, version_number=entry["version"], deleted=False
        ).first()
        if version is None:
            raise _error(INVALID_REQUEST, 400)
        pin = _pin(template, version)
        # Every case gets a verdict, so an evaluator needs a pass/fail rule.
        if not pinned_pass_rule(pin["binding"]):
            raise _error(INVALID_REQUEST, 400)
        pinned.append(pin)
    return pinned


def _pin(template, version):
    return {
        "templateId": str(template.id),
        "version": version.version_number,
        "versionId": str(version.id),
        "contentHash": version_content_hash(version),
        "templateHash": template_content_hash(template),
        "binding": {
            "output_type_normalized": version.output_type_normalized,
            "pass_threshold": version.pass_threshold,
            "config_snapshot": version.config_snapshot or {},
        },
    }


def _effective_expiry(expires_at, now):
    seconds = (expires_at - now).total_seconds()
    if not MIN_CREDENTIAL_SECONDS <= seconds <= MAX_CREDENTIAL_SECONDS:
        raise _error(CREDENTIAL_EXPIRY, 400)
    return min(expires_at, now + timedelta(seconds=MAX_CREDENTIAL_SECONDS))


def get_origin(organization):
    row = AgentEndpointOrigin.objects.filter(organization=organization).first()
    return row.origin if row else None


def create_evaluation(*, organization, workspace, user, datasets, body, now=None):
    """Create or replay an evaluation. Returns ``(evaluation, created)``."""
    now = now or timezone.now()
    digest = request_digest(body)
    existing = VersionEvaluation.objects.filter(
        organization=organization, evaluation_id=body["evaluationId"]
    ).first()
    if existing is not None:
        if existing.request_digest == digest and existing.workspace_id == getattr(
            workspace, "id", None
        ):
            return existing, False
        raise _error(CONFLICT, 409)
    expiry = _effective_expiry(body["runCredential"]["expiresAt"], now)
    ref = body["dataset"]
    version = DatasetVersion.no_workspace_objects.filter(
        id=ref["datasetVersion"],
        dataset_id=ref["datasetId"],
        dataset__in=datasets,
        deleted=False,
    ).first()
    if version is None:
        raise _error(NOT_FOUND, 404)
    pinned = _pin_evaluators(body["evaluators"], organization.id, workspace.id)
    try:
        url = require_under_origin(body["endpoint"]["url"], get_origin(organization))
    except OriginRefused:
        raise _error(ENDPOINT_ORIGIN, 400) from None
    try:
        with transaction.atomic():
            evaluation = VersionEvaluation.objects.create(
                organization=organization,
                workspace=workspace,
                evaluation_id=body["evaluationId"],
                target=body["target"],
                dataset_ref=ref,
                evaluators=body["evaluators"],
                pinned_evaluators=pinned,
                request_digest=digest,
                dataset_version=version,
                dataset_content_hash=version.content_hash,
                evaluator_digest=evaluator_digest(pinned),
                endpoint_url=url,
                encrypted_credential=CredentialManager.encrypt(
                    {"token": body["runCredential"]["token"]}
                ),
                credential_expires_at=expiry,
            )
    except IntegrityError:
        winner = VersionEvaluation.objects.filter(
            organization=organization, evaluation_id=body["evaluationId"]
        ).first()
        if (
            winner is not None
            and winner.request_digest == digest
            and winner.workspace_id == workspace.id
        ):
            return winner, False
        raise _error(CONFLICT, 409) from None
    return evaluation, True


# ------------------------------------------------------------------ reading


def get_evaluation(*, organization, workspace, evaluation_id):
    evaluation = VersionEvaluation.objects.filter(
        organization=organization,
        workspace=workspace,
        evaluation_id=evaluation_id,
    ).first()
    if evaluation is None:
        raise _error(NOT_FOUND, 404)
    return reconcile(evaluation)


def _case_ids(evaluation):
    return [
        str(value)
        for value in DatasetVersionItem.no_workspace_objects.filter(
            dataset_version_id=evaluation.dataset_version_id, deleted=False
        )
        .order_by("example_id")
        .values_list("example_id", flat=True)
    ]


def _drift(evaluation):
    """The failure code when the dataset version or a pinned evaluator changed."""
    version = DatasetVersion.no_workspace_objects.filter(
        id=evaluation.dataset_version_id, deleted=False
    ).first()
    if version is None or version.content_hash != evaluation.dataset_content_hash:
        return DATASET_VERSION_CHANGED
    for pin in evaluation.pinned_evaluators:
        current = EvalTemplateVersion.all_objects.filter(id=pin["versionId"]).first()
        if (
            current is None
            or current.deleted
            or version_content_hash(current) != pin["contentHash"]
        ):
            return EVALUATOR_CHANGED
        template = EvalTemplate.no_workspace_objects.filter(
            id=pin["templateId"], deleted=False
        ).first()
        if template is None or template_content_hash(template) != pin.get(
            "templateHash"
        ):
            return EVALUATOR_CHANGED
    return None


def reconcile(evaluation, now=None):
    """Apply expiry and drift to a live evaluation; terminal ones are left as they are."""
    if evaluation.is_terminal:
        return evaluation
    now = now or timezone.now()
    code = _drift(evaluation)
    if code is not None:
        return finish(evaluation, VersionEvaluation.Status.FAILED, code)
    if now >= evaluation.credential_expires_at:
        return finish(
            evaluation, VersionEvaluation.Status.COMPLETED, CREDENTIAL_EXPIRED
        )
    return evaluation


def _binding(pin):
    return pin["binding"]


def _score_value(ref):
    value = ref.get("value", ref.get("score"))
    if ref.get("status") == "assessed" and type(value) in (int, float):
        return value
    return None


def compute_verdicts(evaluation):
    """One ``{caseId, verdict, score?}`` per dataset-version item, sorted by caseId."""
    run_items = {}
    if evaluation.run_id:
        run_items = {
            str(item.example_id): item
            for item in ExperimentRunItem.no_workspace_objects.filter(
                run_id=evaluation.run_id, deleted=False, trial_number=1
            )
        }
    pins = evaluation.pinned_evaluators
    verdicts = []
    for case_id in _case_ids(evaluation):
        item = run_items.get(case_id)
        verdict = {"caseId": case_id, "verdict": "error"}
        if item is not None and item.status == "completed":
            refs = {
                str(ref.get("evaluator_version_id", ref.get("version_id"))): ref
                for ref in item.score_refs or []
            }
            outcomes, numbers = [], []
            for pin in pins:
                ref = refs.get(pin["versionId"])
                value = _score_value(ref) if ref else None
                outcomes.append(
                    None if value is None else pinned_score_passes(value, _binding(pin))
                )
                if value is not None:
                    numbers.append(value)
            if any(outcome is False for outcome in outcomes):
                verdict["verdict"] = "fail"
            elif outcomes and all(outcome is True for outcome in outcomes):
                verdict["verdict"] = "pass"
            if verdict["verdict"] != "error" and len(numbers) == 1:
                verdict["score"] = numbers[0]
        verdicts.append(verdict)
    return verdicts


def counts(evaluation):
    cases = len(_case_ids(evaluation))
    result = {"cases": cases, "pass": 0, "fail": 0, "error": 0}
    if evaluation.is_terminal:
        for verdict in compute_verdicts(evaluation):
            result[verdict["verdict"]] += 1
    return result


def verdict_page(evaluation, cursor):
    if not evaluation.is_terminal:
        raise _error(NOT_TERMINAL, 409)
    verdicts = compute_verdicts(evaluation)
    start = 0
    if cursor:
        try:
            start = int(cursor)
        except ValueError:
            raise _error(INVALID_REQUEST, 400) from None
        if start < 0:
            raise _error(INVALID_REQUEST, 400)
    page = verdicts[start : start + PAGE_SIZE]
    following = start + PAGE_SIZE
    return page, str(following) if following < len(verdicts) else None


def present(evaluation):
    dataset = dict(evaluation.dataset_ref)
    if evaluation.is_terminal:
        dataset["caseIds"] = _case_ids(evaluation)
    body = {
        "evaluationId": evaluation.evaluation_id,
        "status": evaluation.status,
        "target": evaluation.target,
        "dataset": dataset,
        "evaluators": evaluation.evaluators,
        "evaluatorDigest": evaluation.evaluator_digest,
        "counts": counts(evaluation),
    }
    if evaluation.failure_code:
        body["failureCode"] = evaluation.failure_code
    return body


# ------------------------------------------------------------ state changes


def _case_text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and isinstance(value.get("text"), str):
        return value["text"]
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _run_for(evaluation):
    """The evaluation's run, created with its pinned plan on first use."""
    with force_primary(), transaction.atomic():
        locked = VersionEvaluation.objects.select_for_update().get(pk=evaluation.pk)
        if locked.run_id:
            return locked.run
        version = locked.dataset_version
        last = ExperimentRun.all_objects.filter(
            dataset_version__dataset_id=version.dataset_id
        ).aggregate(last=Max("ordinal"))["last"]
        run = ExperimentRun(
            dataset_version=version,
            ordinal=(last or 0) + 1,
            task_kind=ExperimentRun.TaskKind.EXTERNAL,
            status=ExperimentRun.Status.DRAFT,
            evaluator_versions=[
                {
                    "evaluator_version_id": pin["versionId"],
                    "template_id": pin["templateId"],
                    "version": pin["version"],
                }
                for pin in locked.pinned_evaluators
            ],
            metadata={"source": "version_evaluation"},
        )
        run.full_clean(validate_unique=False, validate_constraints=False)
        run.save()
        VersionEvaluation.objects.filter(pk=locked.pk).update(run=run)
        evaluation.run_id = run.id
        return run


def _scope_args(evaluation):
    return {
        "organization_id": evaluation.organization_id,
        "workspace_id": evaluation.workspace_id,
    }


def _finish_unfinished(evaluation, code):
    """Finish every case that has no terminal result as an error with ``code``."""
    if not evaluation.run_id:
        return
    run = ExperimentRun.no_workspace_objects.get(pk=evaluation.run_id)
    if run.status not in ("running", "partial"):
        return
    scope = _scope_args(evaluation)
    done = set(
        ExperimentRunItem.no_workspace_objects.filter(
            run=run, deleted=False, status__in=("completed", "failed", "skipped")
        ).values_list("example_id", flat=True)
    )
    for case_id in _case_ids(evaluation):
        if case_id in {str(value) for value in done}:
            continue
        receipt = f"version-evaluation:{evaluation.id}:{case_id}"
        item: ExperimentRunItem | None
        try:
            item = writes.claim_run_item(
                run_id=run.id, example_id=case_id, receipt_key=receipt, **scope
            )
        except writes.RunWriteError:
            item = ExperimentRunItem.no_workspace_objects.filter(
                run=run, example_id=case_id, trial_number=1, deleted=False
            ).first()
            if item is None:
                continue
        try:
            writes.record_run_item_result(
                item_id=item.id,
                status="failed",
                receipt_key=receipt,
                error={"code": code},
                **scope,
            )
        except writes.RunWriteError:
            continue


def finish(evaluation, status, code="", *, cancelled=False):
    """Make the evaluation terminal: finish the rest as error, null the credential.

    Finishers are serialized on the evaluation row; the first one wins.
    """
    with force_primary(), transaction.atomic():
        fresh = VersionEvaluation.objects.select_for_update().get(pk=evaluation.pk)
        if fresh.is_terminal:
            evaluation.__dict__.update(fresh.__dict__)
            return evaluation
        _finish_unfinished(fresh, code or "cancelled")
        if fresh.run_id:
            scope = _scope_args(fresh)
            run = ExperimentRun.no_workspace_objects.get(pk=fresh.run_id)
            try:
                if run.status in ("draft", "queued"):
                    writes.transition_run(run_id=run.id, status="cancelled", **scope)
                elif run.status in ("running", "partial"):
                    if cancelled:
                        writes.transition_run(
                            run_id=run.id, status="cancelled", **scope
                        )
                    else:
                        writes.finalize_run(run_id=run.id, **scope)
            except writes.RunWriteError:
                try:  # a run that cannot be finalized is still closed
                    writes.transition_run(run_id=run.id, status="cancelled", **scope)
                except writes.RunWriteError:
                    logger.warning("version_evaluation_run_not_finalized")
        now = timezone.now()
        VersionEvaluation.objects.filter(pk=fresh.pk).update(
            status=status,
            failure_code=code,
            encrypted_credential=None,
            completed_at=now,
            updated_at=now,
        )
        fresh.refresh_from_db()
    evaluation.__dict__.update(fresh.__dict__)
    return evaluation


def sweep_stale(now=None):
    """Delete the run credential of every evaluation that can no longer finish.

    A run that never reaches ``finish`` (time-limit kill, redelivery that returned
    early, a lost enqueue) would otherwise keep its ciphertext. Evaluations past
    ``credential_expires_at`` complete as expired; live ones older than
    ``STUCK_SECONDS`` fail; either way the unfinished cases end as error and the
    ciphertext is nulled. Returns how many evaluations it ended.
    """
    now = now or timezone.now()
    stale = VersionEvaluation.objects.filter(
        Q(credential_expires_at__lte=now)
        | Q(created_at__lte=now - timedelta(seconds=STUCK_SECONDS)),
        status__in=[
            VersionEvaluation.Status.QUEUED,
            VersionEvaluation.Status.RUNNING,
        ],
    )
    ended = 0
    for evaluation in stale.iterator():
        try:
            if now >= evaluation.credential_expires_at:
                finish(
                    evaluation, VersionEvaluation.Status.COMPLETED, CREDENTIAL_EXPIRED
                )
            else:
                finish(evaluation, VersionEvaluation.Status.FAILED, "execution_failed")
            ended += 1
        except Exception:
            logger.exception("version_evaluation_sweep_failed")
    # Belt and braces: a terminal row never keeps its ciphertext.
    VersionEvaluation.objects.filter(
        status__in=list(VersionEvaluation.TERMINAL), encrypted_credential__isnull=False
    ).update(encrypted_credential=None)
    return ended


def cancel(*, organization, workspace, evaluation_id):
    evaluation = get_evaluation(
        organization=organization, workspace=workspace, evaluation_id=evaluation_id
    )
    if evaluation.is_terminal:
        return evaluation
    return finish(evaluation, VersionEvaluation.Status.CANCELLED, "", cancelled=True)


# ----------------------------------------------------------------- executing


def _count_run(result, template, model, organization_id, workspace_id):
    """Count a finished run like any other evaluation run. Never fails the case."""
    try:
        from ee.usage.schemas.events import UsageEvent
        from ee.usage.services.config import BillingConfig
        from ee.usage.services.emitter import emit
        from ee.usage.utils.event_properties import token_usage_properties
    except ImportError:
        return
    from agentic_eval.core_evals.fi_utils.token_count_helper import usage_cost
    from sdk.utils.helpers import (
        _emit_jev_usage,
        _get_api_call_type,
        _get_billing_event_type,
    )

    try:
        if _emit_jev_usage(
            result.evaluator,
            org_id=str(organization_id),
            run_id=str(uuid4()),
            workspace_id=workspace_id,
        ):
            return
        event_type = _get_billing_event_type(
            _get_api_call_type(model),
            model,
            result.model_used,
            evaluator=result.evaluator,
            eval_template=template,
        )
        cost, unpriced = usage_cost(result.cost, source="version_evaluation")
        emit(
            UsageEvent(
                org_id=str(organization_id),
                event_type=event_type,
                amount=1,
                properties={
                    "source": "version_evaluation",
                    "source_id": str(template.id),
                    "workspace_id": str(workspace_id or ""),
                    "unit": "check" if event_type == "code_evaluator" else "run",
                    "count_is_runs": True,
                    "raw_cost_usd": str(
                        cost + BillingConfig.get().get_eval_per_run_fee()
                    ),
                    **unpriced,
                    **token_usage_properties(result.token_usage),
                },
            )
        )
    except Exception:
        logger.warning("version_evaluation_usage_emit_failed", exc_info=True)


def run_evaluator_version(template, version, inputs, organization_id, workspace_id):
    """Score one answer with one pinned version; ``(status, number)``.

    The plan and its limits are checked before the run and the run is counted
    after it, like any other evaluation run. A run they refuse is an error.
    """
    from evaluations.engine.runner import EvalRequest, run_eval
    from evaluations.engine.version_switch import build_from_version_enabled
    from model_hub.services.eval_run_admission import run_refusal
    from model_hub.services.eval_template_as_of import template_as_of_version

    try:
        # The definition the engine builds the evaluator from.
        scored = (
            template_as_of_version(template, version)
            if build_from_version_enabled()
            else template
        )
        model = (scored.config or {}).get("model") or scored.model
        if run_refusal(organization_id, model, scored, scored.config) is not None:
            logger.warning("version_evaluation_run_refused")
            return "error", None
        result = run_eval(
            EvalRequest(
                eval_template=template,
                inputs=inputs,
                organization_id=str(organization_id),
                workspace_id=str(workspace_id) if workspace_id else None,
                version_number=version.version_number,
            )
        )
    except Exception:
        logger.exception("version_evaluation_evaluator_failed")
        return "error", None
    _count_run(result, scored, model, organization_id, workspace_id)
    # A true or false failure is the judge's verdict; the value carries it.
    failure: object = result.failure
    if failure and not isinstance(failure, bool):
        return "error", None
    value = result.value
    if isinstance(value, str):
        value = {"Passed": 1, "Failed": 0}.get(value)
    elif isinstance(value, bool):
        value = int(value)
    if type(value) in (int, float) and value == value and abs(value) != float("inf"):
        return "assessed", value
    return "not_assessed", None


def _source(url):
    return {
        "http": {
            "protocol": "a2a",
            "url": url,
            "method": "POST",
            "headers": [
                {
                    "name": "Authorization",
                    "secret_ref": "run_credential",
                    "scheme": "bearer",
                }
            ],
            "body_template": A2A_BODY_TEMPLATE,
            "output_path": "",
            "timeout_seconds": 30,
        },
        "variable_mapping": {A2A_TEXT_VARIABLE: "case"},
    }


def _call_agent(evaluation, token, item):
    # Dial only the organization's registered origin, re-checked right now.
    check_before_dial(evaluation.endpoint_url, get_origin(evaluation.organization))
    return execute_http_row(
        _source(evaluation.endpoint_url),
        values={"case": _case_text(item.input)},
        row_id=str(item.example_id),
        resolve_secret=lambda name: token,
    )


def _score_refs(evaluation, item, output):
    refs = []
    inputs = {
        "input": _case_text(item.input),
        "output": output,
        "expected": _case_text(item.expected) if item.expected is not None else "",
    }
    for pin in evaluation.pinned_evaluators:
        template = EvalTemplate.no_workspace_objects.get(id=pin["templateId"])
        version = EvalTemplateVersion.all_objects.get(id=pin["versionId"])
        state, number = run_evaluator_version(
            template,
            version,
            dict(inputs),
            evaluation.organization_id,
            evaluation.workspace_id,
        )
        ref = {"evaluator_version_id": pin["versionId"], "status": state}
        if state == "assessed":
            ref["value"] = number
        refs.append(ref)
    return refs


def execute(evaluation_id, now=None):
    """Run a queued evaluation to a terminal state. Safe to call twice.

    Whatever goes wrong, the evaluation ends terminal and its credential is gone.
    """
    try:
        return _execute(evaluation_id, now)
    except Exception:
        logger.warning("version_evaluation_execution_failed")
        evaluation = VersionEvaluation.objects.filter(pk=evaluation_id).first()
        if evaluation is None:
            raise
        return finish(evaluation, VersionEvaluation.Status.FAILED, "execution_failed")


def _execute(evaluation_id, now=None):
    with force_primary(), transaction.atomic():
        evaluation = (
            VersionEvaluation.objects.select_for_update()
            .filter(pk=evaluation_id)
            .first()
        )
        if evaluation is None or evaluation.status != VersionEvaluation.Status.QUEUED:
            return evaluation
        evaluation.status = VersionEvaluation.Status.RUNNING
        evaluation.started_at = timezone.now()
        evaluation.save(update_fields=["status", "started_at", "updated_at"])
    code = _drift(evaluation)
    if code is not None:
        return finish(evaluation, VersionEvaluation.Status.FAILED, code)
    run = _run_for(evaluation)
    scope = _scope_args(evaluation)
    plan = _case_ids(evaluation)
    if not plan:
        return finish(evaluation, VersionEvaluation.Status.COMPLETED)
    writes.pin_run_plan(run_id=run.id, expected_items=[(c, 1) for c in plan], **scope)
    writes.transition_run(run_id=run.id, status="queued", **scope)
    writes.transition_run(run_id=run.id, status="running", **scope)
    encrypted_credential = evaluation.encrypted_credential
    if encrypted_credential is None:
        return finish(evaluation, VersionEvaluation.Status.FAILED, "execution_failed")
    token = CredentialManager.decrypt(bytes(encrypted_credential))["token"]
    items = {
        str(item.example_id): item
        for item in DatasetVersionItem.no_workspace_objects.filter(
            dataset_version_id=evaluation.dataset_version_id, deleted=False
        )
    }
    for case_id in plan:
        evaluation.refresh_from_db()
        if evaluation.is_terminal:
            return evaluation
        current = now() if callable(now) else (now or timezone.now())
        if current >= evaluation.credential_expires_at:
            return finish(
                evaluation, VersionEvaluation.Status.COMPLETED, CREDENTIAL_EXPIRED
            )
        code = _drift(evaluation)
        if code is not None:
            return finish(evaluation, VersionEvaluation.Status.FAILED, code)
        _run_case(evaluation, run, items[case_id], token, scope)
    evaluation.refresh_from_db()
    if evaluation.is_terminal:
        return evaluation
    return finish(evaluation, VersionEvaluation.Status.COMPLETED)


def _run_case(evaluation, run, item, token, scope):
    case_id = str(item.example_id)
    receipt = f"version-evaluation:{evaluation.id}:{case_id}"
    try:
        claimed = writes.claim_run_item(
            run_id=run.id, example_id=case_id, receipt_key=receipt, **scope
        )
    except writes.RunWriteError:
        return
    try:
        result = _call_agent(evaluation, token, item)
    except OriginRefused:
        result = {"output": None, "error": {"code": ENDPOINT_ORIGIN}}
    except Exception:
        logger.exception("version_evaluation_agent_call_failed")
        result = {"output": None, "error": {"code": "agent_call"}}
    try:
        if result.get("error") is not None or result.get("output") is None:
            code = (result.get("error") or {}).get("code") or "agent_call"
            writes.record_run_item_result(
                item_id=claimed.id,
                status="failed",
                receipt_key=receipt,
                error={"code": str(code)},
                latency_ms=result.get("latency_ms"),
                **scope,
            )
            return
        refs = _score_refs(evaluation, item, result["output"])
        writes.record_run_item_result(
            item_id=claimed.id,
            status="completed",
            receipt_key=receipt,
            output=result["output"],
            latency_ms=result.get("latency_ms"),
            score_refs=refs,
            **scope,
        )
    except writes.RunWriteError:
        return  # cancelled or finished meanwhile; the result is already settled
