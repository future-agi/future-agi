"""
Seed the built-in (system) personas every organization can pick from.

Adds each persona in simulate/services/system_personas.py that has no live
system row. It never deletes or overwrites a row: a system persona the template
does not define, or one that differs from the template, is reported and kept.
The bootstrap runs this after `seed_system_evals`; a second run changes nothing.
Fails when a template persona is still missing afterwards.

Usage:
    python manage.py seed_system_personas
"""

from django.core.management.base import BaseCommand, CommandError

from simulate.services.insert_system_personas import insert_system_personas


class Command(BaseCommand):
    help = "Add the missing built-in system personas (never deletes or overwrites)."

    def handle(self, *args, **options):
        report = insert_system_personas()
        beside = dict(report.readded)
        for persona_id in report.created:
            pks = beside.get(persona_id)
            suffix = f" beside soft-deleted {', '.join(pks)}" if pks else ""
            self.stdout.write(f"added system persona {persona_id}{suffix}")
        for persona_id, pks in report.duplicate:
            self.stdout.write(
                f"kept {len(pks)} system personas with persona_id {persona_id}: "
                f"duplicates {', '.join(pks)}"
            )
        for persona_id, pk in report.extra:
            self.stdout.write(
                f"kept system persona {persona_id} ({pk}): not in the template"
            )
        for persona_id, pk, fields in report.modified:
            self.stdout.write(
                f"kept system persona {persona_id} ({pk}): differs from the "
                f"template in {', '.join(fields)}"
            )
        for persona_id, error in report.failed.items():
            self.stderr.write(f"could not add system persona {persona_id}: {error}")
        if report.missing or report.failed:
            raise CommandError(
                f"{len(report.expected) - len(report.missing)} of "
                f"{len(report.expected)} system personas present; missing "
                f"{report.missing or 'none'}, failed {list(report.failed) or 'none'}"
            )
        self.stdout.write(
            f"system personas: {len(report.expected)} of {len(report.expected)} "
            f"present, {len(report.created)} added"
        )
