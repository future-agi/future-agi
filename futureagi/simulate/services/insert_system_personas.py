"""
Seed the built-in (system) personas defined in system_personas.py.

The seeder only adds rows: it inserts each template persona that has no live
system row. It never deletes or rewrites a row. A system persona the template
does not define, and a template persona whose row differs from the template,
are logged and left as they are for an operator to review.
"""

from dataclasses import dataclass, field

import structlog
from django.db import DatabaseError, connection, transaction

from simulate.models import Persona
from simulate.services.system_personas import SYSTEM_PERSONAS

logger = structlog.get_logger(__name__)

# Serialises concurrent seeders (e.g. two bootstrap pods). persona_id has no
# unique constraint, so this lock is what keeps a persona from being added twice.
_SEED_PERSONAS_LOCK_KEY = 0x5EED_9E25


@dataclass
class SeedReport:
    expected: list = field(default_factory=list)  # template persona_ids
    created: list = field(default_factory=list)  # persona_ids inserted
    extra: list = field(default_factory=list)  # (persona_id, pk) not in template
    modified: list = field(default_factory=list)  # (persona_id, pk, fields)
    duplicate: list = field(default_factory=list)  # (persona_id, [pks]) live rows
    readded: list = field(default_factory=list)  # (persona_id, [soft-deleted pks])
    failed: dict = field(default_factory=dict)  # persona_id -> error
    missing: list = field(default_factory=list)  # template ids with no live row


def _template_fields(data):
    """The model field values a template entry defines."""
    return {
        "name": data["name"],
        "description": data.get("description", ""),
        "gender": data.get("gender", []),
        "age_group": data.get("age_group", []),
        "location": data.get("location", []),
        "occupation": data.get("occupation", []),
        "personality": data.get("personality", []),
        "communication_style": data.get("communication_style", []),
        "accent": data.get("accent", []),
        "multilingual": data.get("multilingual", False),
        "languages": data.get("languages", []),
        "conversation_speed": data.get("conversation_speed", []),
        "background_sound": _parse_boolean(data.get("background_sound", False)),
        "finished_speaking_sensitivity": data.get("finished_speaking_sensitivity", []),
        "interrupt_sensitivity": data.get("interrupt_sensitivity", []),
        "keywords": data.get("keywords", []),
        "metadata": data.get("custom_properties", {}),
        "additional_instruction": data.get("additional_instruction", ""),
    }


def insert_system_personas(personas_data=None):
    """
    Insert the template personas that are missing; never delete or overwrite.

    Args:
        personas_data: List of persona dictionaries. If None, uses SYSTEM_PERSONAS.

    Returns a SeedReport. Idempotent: a second run inserts nothing.
    """
    if personas_data is None:
        personas_data = SYSTEM_PERSONAS
    report = SeedReport(expected=[data.get("persona_id") for data in personas_data])
    # The primary, where the lock is held, even if reads go to a replica.
    system = Persona.no_workspace_objects.using("default").filter(
        persona_type=Persona.PersonaType.SYSTEM
    )

    with transaction.atomic():
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(%s)", [_SEED_PERSONAS_LOCK_KEY]
                )
        # Read after taking the lock: a concurrent seeder's rows are committed.
        rows: dict[int, list[Persona]] = {}
        for row in system.order_by("persona_id", "created_at"):
            rows.setdefault(row.persona_id, []).append(row)
        # Soft-deleted template rows: re-adding one must be visible in the log.
        deleted: dict[int, list[str]] = {}
        for persona_id, pk in (
            Persona.all_objects.using("default")
            .filter(
                persona_type=Persona.PersonaType.SYSTEM,
                deleted=True,
                persona_id__in=report.expected,
            )
            .order_by("persona_id", "created_at")
            .values_list("persona_id", "pk")
        ):
            deleted.setdefault(persona_id, []).append(str(pk))

        for persona_id, found in rows.items():
            if persona_id in report.expected:
                continue
            for row in found:
                report.extra.append((persona_id, str(row.pk)))
                logger.warning(
                    "system_persona_not_in_template_kept",
                    persona_id=persona_id,
                    pk=str(row.pk),
                )

        for data in personas_data:
            persona_id = data.get("persona_id")
            try:
                values = _template_fields(data)
                if persona_id in rows:
                    if len(rows[persona_id]) > 1:
                        pks = [str(row.pk) for row in rows[persona_id]]
                        report.duplicate.append((persona_id, pks))
                        logger.warning(
                            "system_persona_duplicate_kept",
                            persona_id=persona_id,
                            pks=pks,
                        )
                    for row in rows[persona_id]:
                        fields = sorted(
                            name
                            for name, value in values.items()
                            if getattr(row, name) != value
                        )
                        if fields:
                            report.modified.append((persona_id, str(row.pk), fields))
                            logger.warning(
                                "system_persona_differs_from_template_kept",
                                persona_id=persona_id,
                                pk=str(row.pk),
                                fields=fields,
                            )
                    continue
                # A savepoint, so one failed insert does not abort the others.
                with transaction.atomic():
                    created = Persona.no_workspace_objects.bulk_create(
                        [
                            Persona(
                                persona_type=Persona.PersonaType.SYSTEM,
                                persona_id=persona_id,
                                organization=None,
                                workspace=None,
                                is_default=True,
                                **values,
                            )
                        ]
                    )
                rows[persona_id] = created
                report.created.append(persona_id)
                if persona_id in deleted:
                    report.readded.append((persona_id, deleted[persona_id]))
                    logger.warning(
                        "system_persona_added_beside_soft_deleted",
                        persona_id=persona_id,
                        deleted_pks=deleted[persona_id],
                    )
            # A row the database refuses, or a template entry it cannot be built
            # from: report it and go on with the other personas.
            except (DatabaseError, KeyError, TypeError, ValueError) as exc:
                report.failed[persona_id] = f"{type(exc).__name__}: {exc}"
                logger.error(
                    "system_persona_insert_failed",
                    persona_id=persona_id,
                    error=report.failed[persona_id],
                )

        present = set(
            system.filter(persona_id__in=report.expected).values_list(
                "persona_id", flat=True
            )
        )
        report.missing = [i for i in report.expected if i not in present]
    return report


def _parse_boolean(value):
    """Convert string boolean to actual boolean"""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.lower() in ["true", "1", "yes"]
    return bool(value)


def _parse_int(value, default=5):
    """Convert string to integer with validation"""
    if isinstance(value, int):
        return max(1, min(10, value))  # Clamp between 1-10
    try:
        val = int(value)
        return max(1, min(10, val))  # Clamp between 1-10
    except (ValueError, TypeError):
        return default
