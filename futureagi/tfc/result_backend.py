"""The standard Django result backend, with bounded expiry transactions."""

from datetime import timedelta

from django.db import router, transaction
from django.utils import timezone
from django_celery_results.backends.database import DatabaseBackend

_BATCH_SIZE = 1000


class BatchedDatabaseBackend(DatabaseBackend):
    def cleanup(self):
        if not self.expires:
            return
        cutoff = timezone.now() - timedelta(seconds=self.expires)
        for model in (self.TaskModel, self.GroupModel):
            database = router.db_for_write(model)
            expired = model.objects.using(database).filter(date_done__lt=cutoff)
            while True:
                # Keep the lock and delete in the same short transaction. Skip
                # rows another worker is refreshing; a later run can revisit them.
                with transaction.atomic(using=database):
                    ids = list(
                        expired.select_for_update(skip_locked=True)
                        .order_by("date_done", "pk")
                        .values_list("pk", flat=True)[:_BATCH_SIZE]
                    )
                    if ids:
                        expired.filter(pk__in=ids).delete()
                if len(ids) < _BATCH_SIZE:
                    break
