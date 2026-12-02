"""OTel ingestion → ObservationSpan write path.

CH25-TODO: KEEP-PG. This entire module is the OTel ingest write
endpoint — every ObservationSpan.objects.create() / Trace.objects.get/
create is a dual-write source-of-truth operation (D-027). CH receives
the row via PeerDB CDC after the PG transaction commits. There is no
CH-write path by design; CHSpanReader cannot be applied here.
"""

from typing import Any
from uuid import UUID

import structlog
from django.db import transaction

from model_hub.models.prompt_label import PromptLabel
from model_hub.models.run_prompt import PromptVersion
from tracer.models.observation_span import ObservationSpan
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2.curated_writer import (
    CuratedEndUser,
    CuratedSession,
)
from tracer.services.clickhouse.v2.deterministic_id import (
    deterministic_end_user_id,
    deterministic_trace_session_id,
)
from tracer.utils.helper import get_default_project_session_config
from tracer.utils.otel import convert_otel_span_to_observation_span
from tracer.utils.pii_scrubber import scrub_pii_in_span_batch, scrub_pii_in_value
from tracer.utils.pii_settings import get_pii_settings_for_projects

logger = structlog.get_logger(__name__)

# Attributes this path stores under the key they were sent with, while batch
# ingestion's adapters first move their values elsewhere or drop them. Input and
# output move into content keys, which the batch scrubber reads, so they are
# scrubbed here too. Metadata is scrubbed here as well, although batch ingestion
# stores it unscrubbed under ``metadata``.
#
# ``_CONVERSION_CONTENT_KEYS`` are keys conversion reads into the input and output
# columns, ahead of or in place of ``input.value`` and ``output.value``. The batch
# scrubber's key heuristic matches none of them. They are matched exactly, so
# sibling keys are not caught.
_CONVERSION_CONTENT_KEYS = frozenset(
    {"fi.llm.input", "fi.llm.output", "raw.input", "raw.output"}
)
_ADAPTER_CONTENT_KEY_PREFIXES = (
    "traceloop.entity.input",
    "traceloop.entity.output",
    "traceloop.association.properties",
    "langfuse.observation.input",
    "langfuse.observation.output",
    "langfuse.observation.metadata",
    "langfuse.trace.input",
    "langfuse.trace.output",
    "langfuse.trace.metadata",
)


def _project_name(span: dict) -> str | None:
    """The name the project is resolved by; the lookup compares it as text."""
    name = span.get("project_name")
    return None if name is None or name == "" else str(name)


def _flat_view(span: dict) -> dict:
    """The span in the shape the batch scrubber reads.

    This payload nests resource attributes under ``resource``; the scrubber reads
    them from ``resource_attributes``.
    """
    resource = span.get("resource")
    if not isinstance(resource, dict):
        resource = {}
    return {
        "project_name": _project_name(span),
        "attributes": span.get("attributes"),
        "resource_attributes": resource.get("attributes"),
    }


def _unscannable(view: dict, pii_settings: dict[str, bool]) -> bool:
    """Resource attributes the scrubber would pass through raw, of a project that
    redacts. Conversion stores them as sent."""
    value = view["resource_attributes"]
    enabled = pii_settings.get(view["project_name"], False)
    return enabled and bool(value) and not isinstance(value, dict)


def _scrub_adapter_content(view: dict) -> None:
    """Scrub the attributes named by ``_CONVERSION_CONTENT_KEYS`` and
    ``_ADAPTER_CONTENT_KEY_PREFIXES``."""
    attributes = view["attributes"]
    if not isinstance(attributes, dict):
        return
    scrubbed = {}
    for key, value in attributes.items():
        redact = isinstance(key, str) and (
            key in _CONVERSION_CONTENT_KEYS
            or key.startswith(_ADAPTER_CONTENT_KEY_PREFIXES)
        )
        scrubbed[key] = scrub_pii_in_value(value, strict=True) if redact else value
    view["attributes"] = scrubbed


def _write_back(span: dict, view: dict) -> None:
    """Keep the scrubbed copies: the scrubber replaces dicts and never edits them."""
    if view["attributes"] is not span.get("attributes"):
        span["attributes"] = view["attributes"]
    resource = span.get("resource")
    scrubbed = view["resource_attributes"]
    if isinstance(resource, dict) and scrubbed is not resource.get("attributes"):
        resource["attributes"] = scrubbed


def scrub_pii_in_otel_spans(
    spans: object,
    organization_id: UUID | str,
    workspace_id: UUID | str | None = None,
) -> None:
    """Redact PII in place in the spans whose project enables PII redaction.

    Applies the batch ingestion scrubber, and also scrubs the keys conversion
    reads into the input and output columns (``_CONVERSION_CONTENT_KEYS``) and the
    adapter attributes this path stores as sent (``_ADAPTER_CONTENT_KEY_PREFIXES``).
    Raises ``PIIScrubError`` when a span of such a project cannot be scrubbed, and
    ``ValueError`` when its resource attributes are not an object; the caller must
    then store none of them. Other malformed payloads are left for conversion to
    reject.
    """
    if not isinstance(spans, list):
        return
    span_dicts = [span for span in spans if isinstance(span, dict)]
    # A project is identified as conversion resolves it: by name, project type and
    # the request's workspace.
    projects: set[tuple[str, str | None]] = set()
    for span in span_dicts:
        name = _project_name(span)
        if name:
            projects.add((name, span.get("project_type")))
    if not projects:
        return
    pii_settings = get_pii_settings_for_projects(
        projects, str(organization_id), workspace_id
    )
    views = [_flat_view(span) for span in span_dicts]
    if any(_unscannable(view, pii_settings) for view in views):
        raise ValueError("resource.attributes must be an object")
    scrub_pii_in_span_batch(views, pii_settings)
    for view in views:
        if pii_settings.get(view["project_name"], False):
            _scrub_adapter_content(view)
    for span, view in zip(span_dicts, views, strict=True):
        _write_back(span, view)


def create_single_otel_span(
    data: Any,
    organization_id: UUID | str,
    user_id: UUID | str | None,
    workspace_id: UUID | str | None = None,
    *,
    pii_scrubbed: bool = False,
):
    if not pii_scrubbed:
        scrub_pii_in_otel_spans([data], organization_id, workspace_id)
    parsed_data = convert_otel_span_to_observation_span(
        data, organization_id, user_id, workspace_id
    )

    trace_manager = getattr(Trace, "no_workspace_objects", Trace.objects)
    existing_trace = (
        trace_manager.using("default").filter(id=parsed_data["trace"]).first()
    )
    if existing_trace and existing_trace.project_id != parsed_data["project"].id:
        raise ValueError("Trace does not belong to the resolved project")

    try:
        trace = Trace.objects.using("default").get(
            id=parsed_data["trace"], project=parsed_data["project"]
        )
    except Trace.DoesNotExist:
        try:
            trace, created = Trace.objects.get_or_create(
                id=parsed_data["trace"],
                defaults={
                    "project": parsed_data["project"],
                    **(
                        {"project_version": parsed_data["project_version"]}
                        if parsed_data["project_type"] == "experiment"
                        else {}
                    ),
                },
            )

        except Exception as e:
            logger.exception(f"{e}")
            raise Exception(  # noqa: B904
                "Error creating trace while creating observation span from otel"
            )

    val = parsed_data["observation_span"]
    val["trace"] = trace

    # CH-derived-dimensions P3b flip: NO PG ``EndUser.get_or_create`` (the hot-path
    # round-trip is removed; DESIGN §8 drops the PG write last). Instead STAMP the
    # DETERMINISTIC end_user_id (DESIGN §3) into the span's FK COLUMN. The column is
    # ``db_constraint=False`` (migration 0080), so a bare id needs no PG ``EndUser``
    # row; it carries to the CH span via the ``s.end_user_id`` materialization.
    # ``user_id_type`` is the normalized value (``get_user_id_type``) — the SAME
    # value fed to ``deterministic_end_user_id`` and to the CH ``end_users`` row, so
    # the row's key matches its id and the §11.1a NULL→'' sentinel lines up with the
    # committed read-side remap.
    _ch_end_user = None
    if parsed_data.get("end_user"):
        end_user_data = parsed_data["end_user"]
        if (
            end_user_data.get("user_id") is not None
            and parsed_data["project"].trace_type == "observe"
        ):
            eu_id = deterministic_end_user_id(
                parsed_data["project"].id,
                organization_id,
                end_user_data["user_id"],
                end_user_data.get("user_id_type"),
            )
            val["end_user_id"] = eu_id
            _ch_end_user = CuratedEndUser(
                project_id=parsed_data["project"].id,
                end_user_id=eu_id,
                organization_id=organization_id,
                user_id=str(end_user_data["user_id"]),
                user_id_type=end_user_data.get("user_id_type"),
                user_id_hash=end_user_data.get("user_id_hash"),
                metadata=end_user_data.get("metadata", {}),
            )

    if (
        parsed_data["prompt_details"] is not None
        and val.get("observation_type", None) == "llm"
    ):
        prompt_details = parsed_data["prompt_details"]
        prompt_template_name = prompt_details.get("prompt_template_name", None)
        prompt_template_version = prompt_details.get("prompt_template_version", None)
        prompt_template_label = prompt_details.get("prompt_template_label", None)

        if prompt_template_name and prompt_template_label:
            filters: dict[str, Any] = {
                "original_template__name": prompt_template_name,
                "original_template__organization": organization_id,
                "labels__name": prompt_template_label,
            }

            if prompt_template_version:
                filters["template_version"] = prompt_template_version

            prompt_version = PromptVersion.objects.filter(**filters).first()

            if prompt_version:
                prompt_labels_ids = prompt_version.labels.through.objects.filter(
                    promptversion_id=prompt_version
                ).values_list("promptlabel_id", flat=True)
                req_label = None
                if prompt_labels_ids:
                    req_label = PromptLabel.no_workspace_objects.filter(
                        id__in=prompt_labels_ids, name=prompt_template_label
                    ).first()

                if req_label:
                    val["prompt_version"] = prompt_version
                    val["prompt_label_id"] = str(req_label.id)

    observation_span = ObservationSpan.objects.create(**val)

    if not observation_span:
        raise ValueError("observation_span is None")

    if not observation_span.project:
        raise ValueError(f"Project is None for observation_span {observation_span}")

    if not observation_span.trace:
        raise ValueError(f"Trace is None for observation_span {observation_span}")

    # Update trace with input/output from root span
    if observation_span.parent_span_id is None:
        attrs = val.get("span_attributes") or val.get("eval_attributes") or {}
        input_val = getattr(observation_span, "input", None) or attrs.get("input.value")
        output_val = getattr(observation_span, "output", None) or attrs.get(
            "output.value"
        )
        if input_val:
            trace.input = input_val
        if output_val:
            trace.output = output_val
    trace.save()

    # CH-derived-dimensions P3b flip: NO PG ``TraceSession.get/create``. STAMP the
    # DETERMINISTIC trace_session_id (DESIGN §3) onto ``trace.session_id`` (the
    # COLUMN). ``Trace.session`` is ``db_constraint=False`` (migration 0082), so a
    # bare id needs no PG ``trace_session`` row; it carries to the CH span via the
    # ``t.session_id`` materialization join AND to CH ``traces.session_id`` via
    # ``trace_writer``. The first-session-seeds-the-project's-session_config side
    # effect is preserved, but now idempotently (no PG row to signal "created"):
    # seed only when the project still has no config — fires once per project, then
    # the truthy config skips it.
    _ch_session = None
    if parsed_data["session_name"] is not None:
        ts_id = deterministic_trace_session_id(
            observation_span.project.id, parsed_data["session_name"]
        )
        trace.session_id = ts_id
        trace.save()
        _ch_session = CuratedSession(
            project_id=observation_span.project.id,
            trace_session_id=ts_id,
            external_session_id=parsed_data["session_name"],
        )

        project = observation_span.project
        if not project.session_config:
            project.session_config = get_default_project_session_config()
            project.save(update_fields=["session_config"])

    # CH25: mirror the trace into the CH `traces` table (the app-level
    # replacement for the removed PeerDB CDC path that fed trace_dict). Gate on
    # the ROOT span — it carries the trace's identity + input/output, so this
    # fires ~once per trace instead of once per span. Post-commit + best-effort
    # so a CH hiccup never breaks PG ingestion.
    if observation_span.parent_span_id is None:
        from tracer.services.clickhouse.v2.trace_writer import (
            mirror_traces_to_clickhouse,
        )

        transaction.on_commit(
            lambda tid=str(trace.id): mirror_traces_to_clickhouse([tid])
        )

        # CH25 (P3b flip): mirror the curated EndUser / TraceSession into CH
        # `end_users` / `trace_sessions`, keyed by the DETERMINISTIC id stamped
        # above (_ch_end_user ~L80, _ch_session ~L165). The PG get_or_create is
        # GONE, so we pass the curated fields directly — no PG object, no PG read.
        # Gated on the ROOT span like the trace mirror so it fires ~once per trace,
        # not per span; post-commit + best-effort so a CH hiccup never breaks
        # ingestion.
        if _ch_end_user is not None or _ch_session is not None:
            from tracer.services.clickhouse.v2.curated_writer import (
                mirror_curated_dimensions_to_clickhouse,
            )

            transaction.on_commit(
                lambda eu=_ch_end_user, s=_ch_session: (
                    mirror_curated_dimensions_to_clickhouse(
                        [eu] if eu is not None else None,
                        [s] if s is not None else None,
                    )
                )
            )

    return observation_span
