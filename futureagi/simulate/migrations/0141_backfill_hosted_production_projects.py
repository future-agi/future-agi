"""Backfill ``AgentDefinition.production_project`` for existing hosted agents.

Hosted voice/provider agents created before unified ``production_project`` hold
their real production calls in ``observability_provider.project``. This data
migration links each live hosted agent whose ``production_project`` is null to
its live non-simulation ``observability_provider.project``.

Code agents (whose ``observability_provider`` only gates simulation span
export) are excluded. Any provider project shared by more than one live agent
or already linked as another agent's ``production_project`` is logged and
skipped so the 1-project-per-agent invariant is never violated.
"""

import re
from collections import Counter

import structlog
from django.db import migrations, transaction
from django.db.models import Exists, F, OuterRef

logger = structlog.get_logger(__name__)

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:simulate_agent_definition",
        "postgres:simulate_agent_version",
        "postgres:simulate_agent_version_setup",
        "postgres:simulate_harness_agent_version_runtime",
        "postgres:tracer_observability_provider",
        "postgres:tracer_project",
    ],
    "mitigation": (
        "Idempotently backfills nullable production_project_id on live hosted "
        "agents in non-atomic keyset-paginated batches of 200; skips code "
        "agents, shared provider projects, already-linked projects, cross-org "
        "projects, non-observe projects, and reserved simulation project names."
    ),
    "reviewer": "NVJKKartik",
    "review": "https://github.com/future-agi/future-agi/pull/5656#discussion_r4787103743",
    "large_volume_rehearsal": True,
}

BATCH_SIZE = 200
SOURCE_SETUP_KIND = "source"
STORED_SETUP_STATUS = "stored"
CODE_SOURCE_KINDS = ("github", "archive")
OBSERVE_TRACE_TYPE = "observe"
RESERVED_DOT_PREFIX = "fi.simulation."
SIMULATION_PROJECT_NAME_RE = re.compile(
    r"^fi-simulation-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)


def _candidate_hosted_agents(apps, alias: str) -> list[tuple[object, object]]:
    """Return ``(agent_id, provider_project_id)`` for eligible live hosted agents."""
    AgentDefinition = apps.get_model("simulate", "AgentDefinition")
    AgentVersionSetup = apps.get_model("simulate", "AgentVersionSetup")
    HarnessAgentVersionRuntime = apps.get_model(
        "simulate", "HarnessAgentVersionRuntime"
    )

    is_stored_code_agent = Exists(
        AgentVersionSetup._base_manager.using(alias).filter(
            agent_version__agent_definition_id=OuterRef("pk"),
            agent_version__deleted=False,
            status=STORED_SETUP_STATUS,
            agent_kind=SOURCE_SETUP_KIND,
        )
    )
    has_code_runtime = Exists(
        HarnessAgentVersionRuntime._base_manager.using(alias).filter(
            agent_definition_id=OuterRef("pk"),
            agent_version__deleted=False,
            source_kind__in=CODE_SOURCE_KINDS,
        )
    )

    base_qs = (
        AgentDefinition._base_manager.using(alias)
        .filter(
            deleted=False,
            production_project__isnull=True,
            observability_provider__isnull=False,
            observability_provider__deleted=False,
            observability_provider__project__deleted=False,
            observability_provider__project__simulation_agent__isnull=True,
            observability_provider__project__trace_type=OBSERVE_TRACE_TYPE,
            observability_provider__project__organization_id=F("organization_id"),
        )
        .exclude(observability_provider__project__name__istartswith=RESERVED_DOT_PREFIX)
        .exclude(is_stored_code_agent)
        .exclude(has_code_runtime)
    )

    candidates: list[tuple[object, object]] = []
    after_id = None
    while True:
        page = base_qs.order_by("id")
        if after_id is not None:
            page = page.filter(id__gt=after_id)
        rows = list(
            page.values_list(
                "id",
                "observability_provider__project_id",
                "observability_provider__project__name",
            )[:BATCH_SIZE]
        )
        if not rows:
            break
        for agent_id, project_id, project_name in rows:
            if isinstance(project_name, str) and SIMULATION_PROJECT_NAME_RE.fullmatch(
                project_name
            ):
                continue
            candidates.append((agent_id, project_id))
        if len(rows) < BATCH_SIZE:
            break
        after_id = rows[-1][0]
    return candidates


def backfill_hosted_production_projects(apps, schema_editor) -> None:
    alias = schema_editor.connection.alias
    AgentDefinition = apps.get_model("simulate", "AgentDefinition")

    candidates = _candidate_hosted_agents(apps, alias)
    if not candidates:
        logger.info(
            "backfill_hosted_production_projects_completed",
            linked=0,
            skipped_shared=0,
        )
        return

    project_counts = Counter(project_id for _, project_id in candidates)
    candidate_project_ids = list(project_counts.keys())
    already_linked: set[object] = set()
    for start in range(0, len(candidate_project_ids), BATCH_SIZE):
        chunk = candidate_project_ids[start : start + BATCH_SIZE]
        already_linked.update(
            AgentDefinition._base_manager.using(alias)
            .filter(deleted=False, production_project_id__in=chunk)
            .values_list("production_project_id", flat=True)
        )

    to_link: list[tuple[object, object]] = []
    skipped_shared = 0
    for agent_id, project_id in candidates:
        if project_counts[project_id] > 1 or project_id in already_linked:
            skipped_shared += 1
            logger.warning(
                "backfill_hosted_production_project_skipped_shared",
                agent_definition_id=str(agent_id),
                project_id=str(project_id),
                candidate_count=project_counts[project_id],
                already_linked=project_id in already_linked,
            )
            continue
        to_link.append((agent_id, project_id))

    linked = 0
    for start in range(0, len(to_link), BATCH_SIZE):
        batch = to_link[start : start + BATCH_SIZE]
        with transaction.atomic(using=alias):
            for agent_id, project_id in batch:
                updated = (
                    AgentDefinition._base_manager.using(alias)
                    .filter(
                        id=agent_id,
                        deleted=False,
                        production_project__isnull=True,
                    )
                    .update(production_project_id=project_id)
                )
                linked += updated

    logger.info(
        "backfill_hosted_production_projects_completed",
        linked=linked,
        skipped_shared=skipped_shared,
    )


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("simulate", "0140_simulate_ask_and_eval_result"),
    ]

    operations = [
        migrations.RunPython(
            backfill_hosted_production_projects,
            migrations.RunPython.noop,
        ),
    ]
