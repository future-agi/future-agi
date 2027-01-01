"""Temporal activities for Topics setup.

The preview reads a sample of a project's sessions with
``ee.agenthub.topics.discover`` and keeps what it found in the Django cache
(``tracer.services.topics.setup_preview``); it writes nothing to the
database and leaves the project's Topics settings as they are.

Topics is Enterprise-only. Its views check the licence and the model gate on
every request, and the preview checks both again for the organization, so a
preview whose licence lapsed fails with a clear reason instead of reading.
An entitlement service that can't answer is retried, not taken for a
refusal. Failures are recorded as codes the setup page explains, never as an
error's text.
"""

import asyncio
from datetime import timedelta

import structlog
from temporalio import activity
from temporalio.exceptions import ApplicationError

from tfc.temporal.topics.types import TopicSetupFailInput, TopicSetupInput

logger = structlog.get_logger(__name__)

PREVIEW_ERROR = "TopicsPreviewError"
LICENSE_CODE = "license"
FAILED_CODE = "failed"
# The models refuse this install: the preview fails at once, saying why
# (setup_preview.NO_MODEL_CODE).
NO_MODEL_CODE = "no_model"
# The window a scope without dates of its own is read over: a month, so the
# sessions it holds are the sessions a month brings.
WINDOW_DAYS = 30
HEARTBEAT_EVERY = 30  # seconds
NOT_IN_BUILD = "Topics isn't available in this build."
IMPORT_FAILED = "Topics couldn't load in this build."
# Missing-path errors are quiet only on builds that intentionally omit Topics.
_DISCOVER_MODULES = frozenset(
    {"ee", "ee.agenthub", "ee.agenthub.topics", "ee.agenthub.topics.discover"}
)


def _failure(code: str, *, retry: bool = False) -> ApplicationError:
    """A failure the setup page explains by ``code``."""
    return ApplicationError(code, code, type=PREVIEW_ERROR, non_retryable=not retry)


def _denied() -> ApplicationError:
    return ApplicationError(
        "Topics isn't available to this organization.",
        LICENSE_CODE,
        type="CapabilityDenied",
        non_retryable=True,
    )


def require_license(organization_id: str) -> None:
    """Refuse for good when the organization may not use Topics or the
    models it reads sessions with; retry entitlement outages."""
    from tfc.ee_gates import insights_turing_denied
    from tfc.ee_gating import (
        ENTITLEMENT_CHECK_UNAVAILABLE_MESSAGE,
        EEFeature,
        FeatureUnavailable,
        check_ee_feature,
        entitlements_unavailable,
    )

    try:
        check_ee_feature(EEFeature.TOPICS, org_id=str(organization_id))
    except FeatureUnavailable as exc:
        if entitlements_unavailable(exc):
            raise ApplicationError(
                ENTITLEMENT_CHECK_UNAVAILABLE_MESSAGE,
                type="CapabilityUnavailable",
            ) from None
        raise _denied() from None
    if insights_turing_denied(organization_id):
        raise _denied()


def _discover():
    """``ee.agenthub.topics.discover``. Only a confirmed OSS build without the
    optional package is a refusal; a missing module anywhere else is a
    fault."""
    from tfc.capabilities import service
    from tfc.capabilities.registry import FEATURE_TOPICS
    from tfc.ee_loader import _is_oss_mode, has_ee
    from tfc.licensing.types import DeploymentFlavor

    try:
        from ee.agenthub.topics import discover
    except Exception as exc:  # noqa: BLE001 - any other import failure is a fault
        if (
            isinstance(exc, ModuleNotFoundError)
            and exc.name in _DISCOVER_MODULES
            and service.is_configured()
            and service.get_deployment_flavor() == DeploymentFlavor.OSS
            and _is_oss_mode()
            and FEATURE_TOPICS.oss_locked
        ):
            try:
                absent = not has_ee("ee.usage") and not has_ee("ee.agenthub.topics")
            except Exception:  # noqa: BLE001 - package probes run third-party code
                absent = False
            if absent:
                raise ApplicationError(
                    NOT_IN_BUILD,
                    LICENSE_CODE,
                    type="CapabilityDenied",
                    non_retryable=True,
                ) from None
        raise ApplicationError(
            IMPORT_FAILED, type="TopicsImportError", non_retryable=True
        ) from exc
    return discover


def _window():
    from django.utils import timezone

    end = timezone.now()
    return end - timedelta(days=WINDOW_DAYS), end


def run_preview(input: TopicSetupInput, discover) -> dict:
    """The preview stage, in a database thread: discover topics on a sample
    of the scope with the project's lenses and keep them for the setup
    page. A preview that already ended (a retry after its result was kept)
    or expired is not read again."""
    from ee.agenthub.insights.llm import (
        InsightModelError,
        InsightModelSetupError,
        Spend,
    )
    from tracer.models.project import Project
    from tracer.models.topics import TopicConfig
    from tracer.serializers.topics import BUILTIN_LENSES
    from tracer.services.instant_eval_rows import PopulationUnavailable
    from tracer.services.topics import setup_preview

    entry = setup_preview.get(input.preview_id)
    if entry is None or entry["status"] != setup_preview.RUNNING:
        return {"status": entry["status"] if entry else "expired"}
    require_license(input.organization_id)
    project = Project.no_workspace_objects.filter(
        id=input.project_id, organization_id=input.organization_id
    ).first()
    if project is None:
        raise _failure("project_missing")
    config = TopicConfig.no_workspace_objects.filter(project=project).first()
    scope = [dict(item) for item in input.scope_filters or [] if item]
    window = _window()
    # The scope's own dates, when it has them, say nothing about a month.
    own_dates = len(discover.scope_with_window(scope, window)) == len(scope)
    spend = Spend()
    basic = config is None or config.basic_only
    try:
        found = discover.discover(
            str(project.id),
            lenses=(config.lenses if config else None) or list(BUILTIN_LENSES),
            scope_filters=scope,
            window=window,
            agent_description=config.agent_description if config else "",
            redact_pii=bool(config and config.redact_pii),
            naming_language=config.naming_language if config else "",
            sample_size=input.sample_size,
            basic_only=basic,
            reading_model=(config.reading_model if config else "") or "fast",
            spend=spend,
        )
    except discover.EmbeddingsUnavailable:
        raise _failure("embeddings_unavailable") from None
    except PopulationUnavailable:
        raise _failure("scope_unavailable") from None
    except InsightModelError as exc:
        # The models refuse this install (a license, a rejected key): only
        # an administrator can change that, so no retry.
        if isinstance(exc, InsightModelSetupError) or exc.code:
            raise _failure(NO_MODEL_CODE) from None
        raise _failure("model_unavailable") from None
    if config is not None and not config.basic_only:
        try:
            from ee.agenthub.topics import billing
        except ImportError:
            # Nothing is billed without the billing module (``enable._charge``).
            pass
        else:
            # Before the result is kept: a preview kept is never run again. The
            # id follows the preview, so a retried step is charged once.
            billing.charge_units(
                project.organization,
                project,
                found["summarised"],
                spend,
                f"preview:{input.preview_id}",
            )
    setup_preview.finish(
        input.preview_id,
        found,
        sessions_per_month=None if own_dates else found["population"],
        judged=not basic,
    )
    logger.info(
        "topics_setup_previewed",
        preview_id=input.preview_id,
        project_id=str(project.id),
        sampled=found["sampled"],
        summarised=found["summarised"],
        topics=len(found["topics"]),
        cost_usd=round(spend.cost_usd, 6),
    )
    return {"status": setup_preview.DONE, "topics": len(found["topics"])}


async def _heartbeating(work):
    """Await ``work``, heartbeating while it runs, so Temporal notices a lost
    worker within the heartbeat timeout instead of the whole stage bound."""
    if not activity.in_activity():
        return await work
    task = asyncio.ensure_future(work)
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=HEARTBEAT_EVERY)
            if done:
                return task.result()
            activity.heartbeat()
    finally:
        task.cancel()


async def _in_thread(fn, *args):
    from channels.db import database_sync_to_async

    work = database_sync_to_async(fn, thread_sensitive=False)(*args)
    return await _heartbeating(work)


@activity.defn
async def topics_setup_preview(input: TopicSetupInput) -> dict:
    discover = _discover()
    try:
        summary: dict = await _in_thread(run_preview, input, discover)
        return summary
    except ApplicationError:
        raise
    except Exception as exc:
        logger.exception("topics_setup_preview_failed", preview_id=input.preview_id)
        from tfc.temporal.topics.enable import _model_setup_failed

        # The managed models refusing this install (no Enterprise license):
        # trying again can't help, so the preview ends now, saying why.
        if _model_setup_failed(exc):
            raise _failure(NO_MODEL_CODE) from exc
        raise _failure(FAILED_CODE, retry=True) from exc


@activity.defn
async def topics_setup_preview_fail(input: TopicSetupFailInput) -> None:
    from tracer.services.topics import setup_preview

    # Recording the failure needs no licence: it is how a refused preview ends.
    await _in_thread(setup_preview.fail, input.preview_id, input.code)
