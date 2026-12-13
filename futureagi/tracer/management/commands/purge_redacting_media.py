"""
Enqueue the media purge of every PII-redacting project that still has live
offloaded media.

Turning on PII redaction purges a project's stored media, but a project that
turned redaction on before the purge existed is only purged on its next save.
This one-time command finds those projects. It changes nothing unless
``--apply`` is given: the default is a dry run that prints how many projects
would be purged. Run it on real data only with the owner's go-ahead.

Idempotent: the purge it enqueues skips a project with nothing left, and a
second run enqueues the same projects again at no harm.

Usage:
    python manage.py purge_redacting_media            # dry run
    python manage.py purge_redacting_media --apply
"""

from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = (
        "Enqueue purge_observe_media for every PII-redacting project with live "
        "media rows. Dry run unless --apply."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Enqueue the purges. Without it, only count the projects.",
        )

    def handle(self, *args, **options):
        from tracer.models.observe_media import ObserveMedia
        from tracer.models.project import Project
        from tracer.tasks.media_purge import purge_observe_media
        from tracer.utils.media_offload import project_redacts_pii

        project_ids = list(
            ObserveMedia.all_objects.filter(deleted=False)
            .values_list("project_id", flat=True)
            .distinct()
        )
        redacting = [
            project.pk
            for project in Project.all_objects.filter(pk__in=project_ids).only(
                "id", "metadata"
            )
            if project_redacts_pii(project)
        ]
        if not options["apply"]:
            self.stdout.write(
                f"Dry run: {len(redacting)} redacting project(s) with live media "
                "would be purged. Run with --apply to enqueue."
            )
            return
        for project_id in redacting:
            purge_observe_media.delay(str(project_id))
        self.stdout.write(f"Enqueued the purge of {len(redacting)} project(s).")
